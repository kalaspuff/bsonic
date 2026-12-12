"""Indexes and shard keys declared on models: their stored keys, names and checks.

A model declares indexes with :class:`~bsonic.Index` class attributes and the ``index=``,
``unique=`` and ``ttl()`` field options, and its shard key with :class:`ShardKey`.
:func:`model_indexes` resolves them, for the collection of a model and every class that shares
it, into :class:`DeclaredIndex` es: stored keys, names, partial filters and options, which
``client.ensure_indexes()`` compares with the collection's.
"""

from __future__ import annotations

import difflib
import hashlib
import sys
import time
import warnings
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from dataclasses import field as dc_field
from typing import TYPE_CHECKING, Any, Final, Literal

from bsonic import _core
from bsonic._utils import seconds, with_article
from bsonic.collection import TEXT_LANGUAGES, Index, LintCode, _index_keys

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import timedelta

    from bsonic._core import IndexDict
    from bsonic.client import Client
    from bsonic.collection import Collection
    from bsonic.errors import IndexConflictError
    from bsonic.models import _Persistence

__all__ = [
    "CollectionEntry",
    "IndexEntry",
    "IndexLint",
    "IndexReport",
    "IndexWarning",
    "ShardKey",
    "TimeSeries",
    "declared_models",
    "desc",
    "geosphere",
    "hashed",
    "import_models",
    "text",
]

#: MongoDB's limits: indexes per collection (``_id_`` included) and keys per compound index.
MAX_INDEXES: Final = 64
MAX_KEYS: Final = 32
#: The longest TTL MongoDB takes, in seconds.
MAX_EXPIRE_AFTER: Final = 2_147_483_647
#: The longest bucket span of a time series collection MongoDB takes, in seconds (a year).
MAX_BUCKET_SPAN: Final = 31_536_000
#: The granularities of time series collections, and the bucket span of each (MongoDB's).
GRANULARITY_SPANS: Final[Mapping[str, int]] = {"seconds": 3_600, "minutes": 86_400, "hours": 2_592_000}
#: The bucket rounding of each granularity, in seconds (MongoDB's): a collection with a bucket span of
#: its own takes a granularity only if its span and rounding are at least as long as the collection's.
_GRANULARITY_ROUNDINGS: Final[Mapping[str, int]] = {"seconds": 60, "minutes": 3_600, "hours": 86_400}
#: What a partial filter may use (MongoDB's partial indexes).
_PARTIAL_OPERATORS: Final = frozenset({"$eq", "$exists", "$gt", "$gte", "$lt", "$lte", "$type", "$in"})
#: The kinds of keys that model indexes take.
_MODEL_KINDS: Final = (1, -1, "hashed", "text", "2dsphere")
#: The kinds of keys whose index is not a b-tree of their values: one of them per index (MongoDB's
#: index plugins), and such an index never serves a query that a b-tree index does.
_PLUGINS: Final = ("hashed", "text", "2dsphere")


def desc(field: str) -> tuple[str, Literal[-1]]:
    """A descending index key: ``bsonic.Index("kind", bsonic.desc("rating"))``."""
    if not isinstance(field, str) or not field:
        raise TypeError(_takes_a_name("desc", field))
    return (field, -1)


def _takes_a_name(function: str, field: object) -> str:
    """The message of ``bsonic.desc()`` (and the like) given something else than a field name (the error path)."""
    from bsonic.expressions import Path, _spelled

    if function == "desc" and isinstance(field, Path):
        return (
            f"desc() takes a field name (an index key: bsonic.desc({field._python!r})), got the path {field!r}: "
            f"to sort by it, write {_spelled(field)}.desc()"
        )
    if isinstance(field, Path):
        return f"{function}() takes a field name, got the path {field!r}: write bsonic.{function}({field._python!r})"
    return f"{function}() takes a field name, got {field!r}"


def hashed(field: str) -> tuple[str, Literal["hashed"]]:
    """A hashed key of an index or a shard key: ``bsonic.ShardKey(bsonic.hashed("id"))``."""
    if not isinstance(field, str) or not field:
        raise TypeError(_takes_a_name("hashed", field))
    return (field, "hashed")


def text(field: str) -> tuple[str, Literal["text"]]:
    """A key of a text index, which holds the words of a ``str`` field: ``bsonic.Index(bsonic.text("title"))``.

    A text index's keys are the fields a text search (``bsonic.text_search()``) reads, side by
    side, with ``weights=``, ``default_language=`` and ``language_override=``; a collection has
    one text index at most.
    """
    if not isinstance(field, str) or not field:
        raise TypeError(_takes_a_name("text", field))
    return (field, "text")


def geosphere(field: str) -> tuple[str, Literal["2dsphere"]]:
    """A key of a ``2dsphere`` index, which holds the GeoJSON values of a :mod:`bsonic.geo` field.

    ``bsonic.Index(bsonic.geosphere("location"))``: the index that ``near()`` needs, and that
    serves ``within()`` and ``intersects()``.
    """
    if not isinstance(field, str) or not field:
        raise TypeError(_takes_a_name("geosphere", field))
    return (field, "2dsphere")


def _model_classes() -> Iterator[type]:
    """Every class derived from :class:`~bsonic.Model` and :class:`~bsonic.PydanticModel`, in definition order."""
    from bsonic.models import Model

    roots: list[type] = [Model]
    pydantic = sys.modules.get("bsonic._pydantic")  # not imported: no pydantic model exists
    if pydantic is not None:
        roots.append(pydantic.PydanticModel)
    for root in roots:
        pending = [*reversed(type.__subclasses__(root))]
        while pending:
            klass = pending.pop()
            # Created to the end: a class that bsonic refused stays among its base's subclasses
            # while something holds it (the traceback of its error), and is no model.
            if type.__getattribute__(klass, "__dict__").get("__bsonic_created__"):
                yield klass
            pending.extend(reversed(type.__subclasses__(klass)))


def declared_models(
    *, module: str | Sequence[str] | None = None, local: bool = False
) -> tuple[type[_Persistence], ...]:
    """The concrete models defined so far, in the order their classes were defined.

    ``client.ensure_indexes()`` takes them when given no models. Every class that derives from
    :class:`~bsonic.Model` or :class:`~bsonic.PydanticModel` counts once it is created, except
    abstract ones, so that an application's models are registered by importing them. The
    registry is Python's own list of a class's subclasses, which holds classes weakly: a model
    leaves it once nothing refers to its class and the garbage collector has freed it, which may
    be well after the function that defined it returned.

    That is why models defined inside a function (a test's own, the models of a factory) are left
    out unless ``local=True``: a test that defines one would otherwise have later
    ``ensure_indexes()`` calls take it, whatever its indexes, until it is collected. Ensure those
    by naming them.

    Example::

        bsonic.declared_models(module="myapp")  # the models of myapp and its submodules

    Args:
        module: Only models defined in this module or its submodules (or in any of these, given
            several; none given, no models).
        local: Include models defined inside functions.
    """
    modules = (module,) if isinstance(module, str) else tuple(module or ())
    prefixes = tuple(f"{name}." for name in modules)
    found: list[type] = []
    for klass in _model_classes():
        if _abstract(klass) or (not local and "<locals>" in klass.__qualname__):
            continue
        if module is not None and klass.__module__ not in modules and not klass.__module__.startswith(prefixes):
            continue
        found.append(klass)
    return tuple(found)  # type: ignore[arg-type]  # models, all of them


def import_models(*modules: str) -> tuple[type[_Persistence], ...]:
    """Imports the modules that define an application's models, packages with their submodules, and returns the models.

    A model is known to bsonic once its class is created, so once its module is imported: the
    delete rules of references (``field(on_delete=...)``) are those of the models that exist,
    and ``ensure_indexes()`` without models ensures those. Call it as the application, a worker or
    a script starts, so that a delete of an ``Author`` applies the rule of ``Book.author`` even
    where nothing imported the module of ``Book`` (ADR 0038).

    Example::

        bsonic.import_models("myapp.models")  # myapp/models/__init__.py, books.py, authors.py, ...

    Args:
        modules: Module names. A package is imported with every module and package under it.

    Returns:
        The models those modules define (``declared_models(module=modules)``).

    Raises:
        ImportError: A module cannot be imported (raised as the import raised it).
        ConfigurationError: No module was named, or one defines no models.
    """
    import importlib
    import pkgutil

    from bsonic.errors import ConfigurationError

    if not modules:
        raise ConfigurationError("import_models() needs the names of the modules that define the models")
    for name in modules:
        if not isinstance(name, str):
            raise TypeError(f"import_models() takes module names, got {name!r}")
        module = importlib.import_module(name)
        path = getattr(module, "__path__", None)
        if path is not None:  # a package: its submodules, which a package's __init__ may not import
            for found in pkgutil.walk_packages(path, prefix=f"{module.__name__}."):
                importlib.import_module(found.name)
        if not declared_models(module=name):
            raise ConfigurationError(
                f"import_models(): {name!r} defines no models: name the modules (or packages) that define them "
                "(models defined inside functions do not count)"
            )
    return declared_models(module=modules)


@dataclass(frozen=True, slots=True, init=False)
class ShardKey:
    """The shard key of a sharded model, a class attribute of the class that declares the collection.

    Every write of an instance filters on the shard key's fields as read, so that it goes to one
    shard, and the fields cannot change once stored (MongoDB moves a document whose shard key
    changes between shards). ``client.ensure_indexes()`` creates the index that supports it, and
    ``client.shard_collection(Model)`` shards the collection on a development or test cluster.

    Example::

        class Order(bsonic.Model, collection="orders"):
            customer_id: Attr[ObjectId]

            shard_key = bsonic.ShardKey("customer_id", "id")  # ranged; or ShardKey(bsonic.hashed("id"))

    Attributes:
        keys: The fields (names, or dotted paths through embedded documents) and their kind:
            ``1`` (ranged) or ``"hashed"``.
    """

    keys: tuple[tuple[str, int | str], ...]

    def __init__(self, *keys: str | tuple[str, Literal[1, "hashed"]]) -> None:
        pairs = _index_keys(keys)
        for name, kind in pairs:
            if kind not in (1, "hashed"):
                raise ValueError(f"shard key {name!r} must be ranged (1) or hashed, got {kind!r}")
        if sum(kind == "hashed" for _, kind in pairs) > 1:
            raise ValueError("a shard key has at most one hashed field")
        object.__setattr__(self, "keys", pairs)


@dataclass(frozen=True, slots=True, init=False)
class TimeSeries:
    """The time series collection of a model: ``timeseries=`` of the class that declares the collection.

    MongoDB stores the documents of a time series collection in buckets by their time and meta
    fields, which a collection must be created with: ``client.ensure_indexes()`` creates it (a
    collection that a first insert created is a plain one, and cannot become one). Its documents
    are mostly written once: MongoDB updates only the meta field, of many documents at once
    (``update_many()``), and bsonic refuses the writes it would refuse before anything is sent
    (docs/adr/0053-time-series-collections-and-views-declared-on-models.md).

    Example::

        class Reading(
            bsonic.Model,
            collection="readings",
            timeseries=bsonic.TimeSeries(
                "taken_at", meta_field="sensor", granularity="minutes", expire_after=timedelta(days=30)
            ),
        ):
            taken_at: Attr[datetime]
            sensor: Attr[SensorInfo]
            celsius: Attr[float]

    Attributes:
        time_field: The field of each document's time: a required ``datetime`` field (its Python
            name), stored at the top level.
        meta_field: The field that tells the series apart (a sensor, a source), which buckets
            group documents by: any field other than the id and the time field, and one that holds
            no reference to one of several models (``Ref[A] | Ref[B]``, whose stored order MongoDB's
            sorting of the meta field would turn round) (``None``: none).
        granularity: How far apart a series' documents usually are: ``"seconds"``,
            ``"minutes"`` or ``"hours"`` (``None``: MongoDB's default, ``"seconds"``, unless
            ``bucket_max_span`` is given).
        bucket_max_span: The longest time a bucket holds, in whole seconds (at most a year),
            in place of a granularity.
        expire_after: Delete documents this long (whole seconds) after their time, at most the
            time since 1970 (MongoDB's bound); ``None`` keeps them.
    """

    time_field: str
    meta_field: str | None
    granularity: Literal["seconds", "minutes", "hours"] | None
    bucket_max_span: int | None
    expire_after: int | None

    def __init__(
        self,
        time_field: str,
        *,
        meta_field: str | None = None,
        granularity: Literal["seconds", "minutes", "hours"] | None = None,
        bucket_max_span: float | timedelta | None = None,
        expire_after: float | timedelta | None = None,
    ) -> None:
        for option, name in (("time_field", time_field), ("meta_field", meta_field)):
            if name is None and option == "meta_field":
                continue
            if not isinstance(name, str) or not name:
                raise TypeError(f"TimeSeries: {option} must be a field name, got {name!r}")
            if "." in name:
                raise ValueError(
                    f"TimeSeries: {option} {name!r} is a path: MongoDB takes a top-level field (a field of the model)"
                )
        if meta_field == time_field:
            raise ValueError(f"TimeSeries: meta_field and time_field are both {time_field!r}: name two fields")
        if granularity is not None and granularity not in GRANULARITY_SPANS:
            raise ValueError(f'TimeSeries: granularity must be "seconds", "minutes" or "hours", got {granularity!r}')
        span = _whole_seconds(bucket_max_span, "bucket_max_span", allow_zero=False)
        if span is not None and span > MAX_BUCKET_SPAN:
            raise ValueError(f"TimeSeries: bucket_max_span is at most {MAX_BUCKET_SPAN} seconds (a year), got {span}")
        if span is not None and granularity is not None:
            raise ValueError(
                "TimeSeries: give granularity= or bucket_max_span=, not both: a granularity sets the bucket span "
                f"({', '.join(f'{name}: {value} s' for name, value in GRANULARITY_SPANS.items())})"
            )
        expire = _whole_seconds(expire_after, "expire_after", allow_zero=True)
        if expire is not None and expire > MAX_EXPIRE_AFTER:
            raise ValueError(f"TimeSeries: expire_after is at most {MAX_EXPIRE_AFTER} seconds, got {expire}")
        if expire is not None and expire > (since := int(time.time())):
            # MongoDB 7.0-9.0 refuse it on create and collMod (unlike a TTL index's, which goes to MAX_EXPIRE_AFTER).
            raise ValueError(
                f"TimeSeries: expire_after is at most the time since 1970 ({since} seconds now), as MongoDB takes it "
                f"for a time series collection, got {expire}: leave it out (None) to keep the documents"
            )
        object.__setattr__(self, "time_field", time_field)
        object.__setattr__(self, "meta_field", meta_field)
        object.__setattr__(self, "granularity", granularity)
        object.__setattr__(self, "bucket_max_span", span)
        object.__setattr__(self, "expire_after", expire)

    @property
    def span(self) -> int:
        """The longest time a bucket holds, in seconds: ``bucket_max_span``, or the granularity's."""
        if self.bucket_max_span is not None:
            return self.bucket_max_span
        return GRANULARITY_SPANS[self.granularity or "seconds"]


def _whole_seconds(value: float | timedelta | None, name: str, *, allow_zero: bool) -> int | None:
    try:
        found = seconds(value, name, allow_zero=allow_zero)
    except (TypeError, ValueError) as error:
        raise type(error)(f"TimeSeries: {error}") from None
    if found is None:
        return None
    if not found.is_integer():
        raise ValueError(f"TimeSeries: {name} must be whole seconds, got {value!r}")
    return int(found)


@dataclass(frozen=True, slots=True)
class IndexEntry:
    """One index in an :class:`IndexReport`.

    Attributes:
        collection: The collection's full name (``"app.users"``).
        name: The index's name.
        keys: Its stored keys and their kinds, in order.
    """

    collection: str
    name: str
    keys: Mapping[str, int | str]


@dataclass(frozen=True, slots=True)
class CollectionEntry:
    """A collection that a model declares the kind of (a view, a time series collection), in an :class:`IndexReport`.

    Attributes:
        collection: The collection's full name (``"app.active_products"``).
        kind: ``"view"`` or ``"timeseries"``.
        options: What changed (or would change) in place: a view's ``"viewOn"`` and ``"pipeline"``,
            a time series collection's ``"expireAfterSeconds"``, ``"granularity"`` and
            ``"bucketMaxSpanSeconds"``; empty for a collection created.
    """

    collection: str
    kind: Literal["view", "timeseries"]
    options: tuple[str, ...] = ()


class IndexWarning(UserWarning):
    """The category of the warnings that ``client.ensure_indexes()`` and ``plan_indexes()`` give about declared indexes.

    An index that starts with the id (it is unique already, so no query needs the index to find
    a document by it), an index that another one of the model starts with (the longer one
    serves every query the shorter one does), and a field with a delete rule that no index starts
    with (each delete of what it refers to reads the collection to apply it). They are warnings,
    not refusals: the indexes are created. Silence one with ``Index(..., allow="id_prefix")`` or
    ``allow="redundant"``, or all of them with ``warnings.filterwarnings("ignore",
    category=bsonic.IndexWarning)``; ``report.warnings`` lists them either way.
    """


#: What the index lint finds: what ``Index(allow=...)`` silences, and a delete rule's field
#: without an index (``"delete_rule"``), which has no index to say it on.
type LintFinding = LintCode | Literal["delete_rule"]


@dataclass(frozen=True, slots=True)
class IndexLint:
    """What the lint of declared indexes found, in an :class:`IndexReport`.

    Attributes:
        collection: The collection's full name (``"app.users"``).
        index: The index's name (``"delete_rule"``: the name of the missing one, as
            ``field(index=True)`` names it).
        code: ``"id_prefix"`` (the index starts with the id) or ``"redundant"`` (another index
            starts with its keys), which ``Index(allow=...)`` silences, or ``"delete_rule"`` (a
            field declares a delete rule, ``field(on_delete=...)``, and no index starts with it).
        message: What is wrong, and what to do about it.
        other: The index that makes it redundant (``None`` for the others).
    """

    collection: str
    index: str
    code: LintFinding
    message: str
    other: str | None = None


@dataclass(frozen=True, slots=True)
class IndexReport:
    """What ``client.ensure_indexes()`` did, or ``client.plan_indexes()`` would do.

    Attributes:
        created: Indexes built (or to build).
        adopted: Indexes that exist under another name with the declared keys and options, kept
            under their name.
        modified: Indexes whose TTL or ``hidden`` changed in place (``modify=True``).
        unchanged: Declared indexes that exist as declared.
        undeclared: Indexes of the collections that no model declares: left alone.
        change_stream_images: The collections (full names) that now keep pre- and post-images
            for change streams, as their models declare (``change_stream_images=True``).
        created_collections: The views created (or to create), as their models declare them
            (``view_on=``, ``pipeline=``).
        modified_collections: The views whose source or pipeline changed in place (``modify=True``).
        warnings: What the lint of the declared indexes found (also given as
            :class:`IndexWarning` warnings): indexes that start with the id, and indexes that
            another one starts with. Silenced ones (``Index(allow=...)``) are not listed.
    """

    created: tuple[IndexEntry, ...] = ()
    adopted: tuple[IndexEntry, ...] = ()
    modified: tuple[IndexEntry, ...] = ()
    unchanged: tuple[IndexEntry, ...] = ()
    undeclared: tuple[IndexEntry, ...] = ()
    change_stream_images: tuple[str, ...] = ()
    warnings: tuple[IndexLint, ...] = ()
    created_collections: tuple[CollectionEntry, ...] = ()
    modified_collections: tuple[CollectionEntry, ...] = ()


@dataclass(frozen=True, slots=True)
class DeclaredIndex:
    """An index of a model's collection as bsonic creates it.

    Attributes:
        name: The index's name.
        keys: Stored paths and their kinds, in order.
        fields: The Python paths of the keys, as declared (``"address.city"``).
        unique: A unique index.
        expire_after: The TTL in seconds (``None``: none).
        partial_filter: The partial filter, with stored names.
        collation: The collation.
        hidden: Hidden from the query planner.
        declared_by: Where it is declared (``"Member.number_per_org"``, ``"Member.email"``).
        model: The class whose documents it covers (a subclass's indexes cover its entities only).
        types: For a unique index, the ``$type`` condition of each optional key field in its
            partial filter (``{"handle": "string"}``), which equality conditions add.
        weights: A text index's weight of each of its fields, by stored path (1 unless declared).
        default_language: A text index's language (``None``: MongoDB's, English).
        language_override: The field that names a document's language for a text index
            (``None``: MongoDB's, ``"language"``).
    """

    name: str
    keys: tuple[tuple[str, int | str], ...]
    fields: tuple[str, ...]
    unique: bool = False
    expire_after: int | None = None
    partial_filter: Mapping[str, Any] | None = None
    collation: Mapping[str, Any] | None = None
    hidden: bool = False
    declared_by: str = ""
    model: type | None = dc_field(default=None, compare=False, repr=False)
    types: Mapping[str, Any] = dc_field(default_factory=dict, compare=False, repr=False)
    source: Index | None = dc_field(default=None, compare=False, repr=False)
    weights: Mapping[str, int] | None = None
    default_language: str | None = None
    language_override: str | None = None

    @property
    def text(self) -> bool:
        """Whether it is a text index."""
        return any(kind == "text" for _, kind in self.keys)

    @property
    def plugin(self) -> bool:
        """Whether its keys are hashed, text or geospatial: no b-tree of values, which the lint compares."""
        return any(kind in _PLUGINS for _, kind in self.keys)

    def to_index(self) -> Index:
        """The :class:`~bsonic.Index` that creates it on the collection."""
        return Index(
            list(self.keys),
            name=self.name,
            unique=self.unique or None,
            expire_after=self.expire_after,
            partial_filter=self.partial_filter,
            hidden=self.hidden or None,
            collation=self.collation,
            weights=self._declared_weights(),
            default_language=self.default_language,
            language_override=self.language_override,
        )

    def _declared_weights(self) -> dict[str, int] | None:
        """The weights other than 1, which an index takes (``None``: all are 1)."""
        weights = {field: weight for field, weight in (self.weights or {}).items() if weight != 1}
        return weights or None

    def to_core(self) -> IndexDict:
        """The native index specification (``Collection.create_indexes``)."""
        return {
            "keys": dict(self.keys),
            "name": self.name,
            "unique": self.unique or None,
            "sparse": None,
            "expire_after": None if self.expire_after is None else float(self.expire_after),
            "partial_filter": self.partial_filter,
            "hidden": self.hidden or None,
            "collation": self.collation,
            "weights": self._declared_weights(),
            "default_language": self.default_language,
            "language_override": self.language_override,
        }


# ---- declarations ---------------------------------------------------------------------------


def check_declarations(cls: type, namespace: Mapping[str, Any], *, is_model: bool, declares_collection: bool) -> None:
    """Checks a class body's indexes and shard key, which need no field types, when the class is created.

    Raises:
        TypeError: An index or a shard key that MongoDB would refuse, or out of place.
    """
    name = cls.__name__
    for attr, value in namespace.items():
        if isinstance(value, ShardKey):
            where = f"{name}.{attr}"
            if not is_model:
                raise TypeError(f"{where}: shard keys are declared on models")
            if not declares_collection:
                raise TypeError(f"{where}: the shard key is declared on the class that declares the collection")
            if sum(isinstance(other, ShardKey) for other in namespace.values()) > 1:
                raise TypeError(f"{name}: a model has one shard key")
        elif isinstance(value, Index):
            where = f"{name}.{attr}"
            if not is_model:
                raise TypeError(f"{where}: indexes are declared on models, not on embedded documents")
            _check_index(value, where)


def _check_index(index: Index, where: str) -> None:
    keys = index.keys
    for field, kind in keys:
        if kind == "2d":
            raise TypeError(
                f"{where}: model indexes take no 2d keys, which index legacy coordinate pairs on a flat plane: store "
                f"a bsonic.geo value and index it with bsonic.geosphere({field!r})"
            )
        if kind not in _MODEL_KINDS:
            raise TypeError(
                f"{where}: model indexes take ascending, descending, hashed, text and 2dsphere keys, got {kind!r} for "
                f"{field!r}"
            )
    plugins = sorted({str(kind) for _, kind in keys if kind in _PLUGINS})
    if len(plugins) > 1:
        raise TypeError(
            f"{where}: an index has one kind of {', '.join(plugins)} keys (MongoDB refuses more than one index plugin "
            "in an index); declare one index of each"
        )
    if plugins and plugins[0] in ("text", "2dsphere"):
        _check_plugin(index, plugins[0], where)
    if len(keys) > MAX_KEYS:
        raise TypeError(f"{where}: an index has at most {MAX_KEYS} keys, got {len(keys)}")
    if sum(kind == "hashed" for _, kind in keys) > 1:
        raise TypeError(f"{where}: an index has at most one hashed key")
    if index.unique and any(kind == "hashed" for _, kind in keys):
        raise TypeError(f"{where}: hashed indexes cannot be unique")
    if index.sparse is not None:
        raise TypeError(f"{where}: model indexes have no sparse=; a partial_filter= does more")
    if index.expire_after is not None:
        if len(keys) != 1:
            raise TypeError(f"{where}: a TTL index (expire_after=) has one key")
        if keys[0][0] == "_id":
            raise TypeError(f"{where}: a TTL index cannot be on the id")
        if index.expire_after > MAX_EXPIRE_AFTER:
            raise TypeError(f"{where}: expire_after is at most {MAX_EXPIRE_AFTER} seconds, got {index.expire_after:g}")


def _check_plugin(index: Index, kind: str, where: str) -> None:
    """Refuses what a text or ``2dsphere`` index cannot be."""
    name = "a text index" if kind == "text" else "a 2dsphere index"
    if index.unique:
        raise TypeError(f"{where}: {name} cannot be unique; declare the unique keys in an index of their own")
    if index.expire_after is not None:
        raise TypeError(f"{where}: {name} cannot be a TTL index (expire_after=); a TTL index expires by a date field")
    if kind == "text":
        if index.collation is not None:
            raise TypeError(f"{where}: MongoDB's text indexes take no collation; they fold case and diacritics")
        positions = [position for position, (_, key) in enumerate(index.keys) if key == "text"]
        if positions != list(range(positions[0], positions[0] + len(positions))):
            raise TypeError(f"{where}: the text keys of an index are side by side (MongoDB refuses others between)")
        fields = {field for field, key in index.keys if key == "text"}
        for field in index.weights or {}:
            if field not in fields:
                raise TypeError(
                    f"{where}: weights= names {field!r}, which is no text key of the index; weigh its text keys "
                    f"({', '.join(sorted(fields))})"
                )


def _own(cls: type, kind: type) -> list[tuple[str, Any]]:
    return [(attr, value) for attr, value in vars(cls).items() if isinstance(value, kind)]


def _subclasses(cls: type) -> list[type]:
    from bsonic._schema import subclasses

    return subclasses(cls)


def collection_root(cls: type) -> type:
    """The class that declares the collection of ``cls`` (its own, or a base's)."""
    root = cls
    for klass in cls.__mro__[1:]:
        options = type.__getattribute__(klass, "__dict__").get("__bsonic_options__")
        if options is not None and options.is_model and options.collection is not None:
            root = klass
    return root


def shard_key_of(cls: type) -> ShardKey | None:
    """The shard key of a model's collection, if it declares one."""
    root = collection_root(cls)
    for klass in root.__mro__:
        for _, value in _own(klass, ShardKey):
            return value
    return None


def shard_key_fields(cls: type) -> tuple[tuple[str, str, Any], ...]:
    """The shard key of a model as (Python name, stored path, path) triples; empty when it has none.

    Raises:
        TypeError: A shard key field that the model does not have.
    """
    key = shard_key_of(cls)
    if key is None:
        return ()
    where = f"{collection_root(cls).__name__}.shard_key"
    return tuple((field, *_stored(cls, field, where)) for field, _ in key.keys)


def model_indexes(cls: type) -> tuple[DeclaredIndex, ...]:
    """The indexes of a model's collection: of the class that declares it and of every subclass.

    Raises:
        TypeError: A key that names no field, a partial filter that MongoDB refuses, two indexes
            with one name, more indexes than MongoDB allows, or a unique index that a sharded
            collection cannot enforce.
    """
    from bsonic.models import schema_of

    root = collection_root(cls)
    classes = [root, *(klass for klass in _subclasses(root) if not _abstract(klass))]
    if cls not in classes and not _abstract(cls):
        # A class being defined is no subclass bsonic counts until it is created: its own
        # indexes are checked now, with those of its collection.
        classes.append(cls)
    declared: list[DeclaredIndex] = []
    for klass in classes:
        scope = _entity_filter(klass, root)
        schema = schema_of(klass)
        for spec in schema.declared.values():
            if spec.info.role == "ttl" or spec.info.unique or spec.info.index:
                owner = _owner(klass, spec.name)
                if owner is not klass and not (klass is root and _abstract(owner)):
                    continue  # declared by a base: that class lists it
                index = Index(
                    spec.name,
                    unique=spec.info.unique or None,
                    expire_after=0 if spec.info.role == "ttl" else None,
                )
                # Declared by a field option: no Index of the class's body stands for it.
                resolved = _resolve(klass, index, f"{klass.__name__}.{spec.name}", scope)
                declared.append(replace(resolved, source=None))
        bases = [klass] if klass is not root else [klass, *(base for base in klass.__mro__[1:] if _abstract(base))]
        for owner in bases:
            # The classes whose documents the index holds: this one and its subclasses.
            indexed = [klass, *(other for other in classes if other is not klass and issubclass(other, klass))]
            for attr, index in _own(owner, Index):
                declared.append(_resolve(klass, index, f"{owner.__name__}.{attr}", scope, indexed))
    key = shard_key_of(root)
    if type.__getattribute__(root, "__bsonic_options__").view_on is not None:
        _check_view(root, classes, declared, key)
    if type.__getattribute__(root, "__bsonic_options__").timeseries is not None:
        _check_timeseries(root, classes, declared, key)
    if key is not None:
        declared.extend(_shard_key_index(root, key, declared))
    _check_collection(root, declared)
    return tuple(declared)


def _check_view(root: type, classes: Sequence[type], declared: Sequence[DeclaredIndex], key: ShardKey | None) -> None:
    """Refuses what a view's model declares that a view cannot have: indexes, a shard key, delete rules.

    MongoDB keeps no documents of a view: its reads run the view's pipeline over the source's
    documents, through the source's indexes, and it refuses every write (166).
    """
    from bsonic.models import schema_of

    source = type.__getattribute__(root, "__bsonic_options__").view_on.__name__
    if declared:
        index = declared[0]
        raise TypeError(
            f"{index.declared_by}: {root.__name__} is a view of {source}'s collection, and MongoDB keeps no indexes "
            f"of views (its reads use {source}'s): declare the index on {source}"
        )
    if key is not None:
        raise TypeError(
            f"{root.__name__}.shard_key: {root.__name__} is a view of {source}'s collection, which holds no "
            f"documents to shard: declare the shard key on {source}"
        )
    for klass in classes:
        for spec in schema_of(klass).delete_rules:
            raise TypeError(
                f"{klass.__name__}.{spec.name}: {root.__name__} is a view of {source}'s collection, which MongoDB "
                f"keeps read-only, so no delete rule (on_delete=) can change its documents: declare the rule on "
                f"{source}'s field"
            )
        for spec in schema_of(klass).owned_files:
            raise TypeError(
                f"{klass.__name__}.{spec.name}: {root.__name__} is a view of {source}'s collection, which MongoDB "
                f"keeps read-only, so no delete of its documents deletes the files they own (owns_files=): declare "
                f"it on {source}'s field"
            )


def timeseries_fields(root: type) -> tuple[str, str | None]:
    """The stored names of the time and meta fields of a time series model's collection."""
    from bsonic.models import schema_of

    timeseries: TimeSeries = type.__getattribute__(root, "__bsonic_options__").timeseries
    declared = schema_of(root).declared
    meta = timeseries.meta_field
    return declared[timeseries.time_field].stored, declared[meta].stored if meta is not None else None


def _check_timeseries(
    root: type, classes: Sequence[type], declared: Sequence[DeclaredIndex], key: ShardKey | None
) -> None:
    """Refuses what a time series model declares that MongoDB refuses on a time series collection.

    The time field must hold a datetime in every document (MongoDB refuses a document without one,
    2), the meta field cannot be the id; unique and text indexes are refused (72), keys of the time
    field but ascending and descending ones and hashed keys of measurement fields (67), and TTL
    indexes unless they are of the time field and their partial filter reads the meta field alone;
    ``version()`` and ``updated_at()`` need updates of one document, which MongoDB refuses, and so
    do the delete rules other than ``"deny"`` in the delete's transaction (263). Sharded time series
    collections are left out.
    """
    from bsonic.models import schema_of

    timeseries: TimeSeries = type.__getattribute__(root, "__bsonic_options__").timeseries
    name = root.__name__
    fields = schema_of(root).declared
    for option, field_name in (("time_field", timeseries.time_field), ("meta_field", timeseries.meta_field)):
        if field_name is None:
            continue
        if field_name not in fields:
            close = difflib.get_close_matches(field_name, list(fields), n=1)
            hint = f" (did you mean {close[0]!r}?)" if close else ""
            raise TypeError(f"{name}: TimeSeries {option} {field_name!r} names no field of {name}{hint}")
        if fields[field_name].role == "id":
            raise TypeError(
                f"{name}: TimeSeries {option} {field_name!r} is the id; MongoDB takes another field "
                "(the id of a time series document is its own)"
            )
    time = fields[timeseries.time_field]
    if time.type.bson != frozenset({"date"}):
        raise TypeError(
            f"{name}.{time.name}: the time field of a time series collection holds a datetime in every document "
            f"(MongoDB refuses a document without one), and {time.name} is {time.type.name}: declare it "
            f"{time.name}: Attr[datetime]"
        )
    if timeseries.meta_field is not None:
        for klass in classes:
            spec = schema_of(klass).declared.get(timeseries.meta_field)
            if spec is not None and _holds_ref_union(spec.type, frozenset()):
                raise TypeError(
                    f"{klass.__name__}.{spec.name}: MongoDB stores the meta field of a time series collection with "
                    "the fields of its documents sorted by name, and a reference to one of several models "
                    '(Ref[A] | Ref[B]) is stored, read and joined as {"model": name, "id": id}, in that order: its '
                    f"documents would not read back. Hold the reference in a field other than the meta field "
                    f"({timeseries.meta_field}), or refer to one model"
                )
    stored_time, meta = timeseries_fields(root)
    for index in declared:
        refused = f"{index.declared_by}: {name}'s collection is a time series collection, and MongoDB refuses"
        if index.text:
            raise TypeError(f"{refused} text indexes on one (72): remove it")
        for (path, kind), field_name in zip(index.keys, index.fields, strict=True):
            if path == stored_time and kind not in (1, -1):
                raise TypeError(
                    f"{refused} keys of its time field but ascending and descending ones (67): index "
                    f"{field_name} ascending (bsonic.Index({field_name!r})) or descending"
                )
            if path != stored_time and not _under(path, meta) and kind == "hashed":
                raise TypeError(
                    f"{refused} hashed keys of its measurement fields (all but the time and meta fields) (67): "
                    f"index {field_name} ascending (bsonic.Index({field_name!r})) or descending, or hash a field "
                    "of the meta field"
                )
        if index.unique:
            raise TypeError(f"{refused} unique indexes on one (72): remove it")
        if index.expire_after is None:
            continue
        expire = "expire documents with TimeSeries(expire_after=...)"
        if meta is not None:
            expire = (
                f"declare it on {timeseries.time_field} with a partial filter on {timeseries.meta_field} alone, "
                f"or {expire}"
            )
        if index.keys[0][0] != stored_time:
            raise TypeError(
                f"{refused} TTL indexes of fields other than the time field ({timeseries.time_field}) on one (72): "
                f"{expire}"
            )
        if not _on_meta(index, meta):
            ttl = f"{refused} TTL indexes unless their partial filter reads the meta field alone on one (72)"
            covered = index.model
            scope = _entity_filter(covered, root) if covered is not None else None
            if covered is not None and scope is not None:
                # A subclass's indexes cover its entities through the type attribute, a measurement field.
                (attribute,) = scope
                read: list[str] = []
                _filter_fields(index.partial_filter or {}, read)
                own = [path for path in read if path != attribute]
                if meta is not None and own and all(_under(path, meta) for path in own):
                    model = covered.__name__
                    raise TypeError(
                        f"{ttl}, and {model}'s indexes cover its documents alone through a partial filter on "
                        f"{attribute}, a measurement field: declare it on {name}, or expire documents with "
                        "TimeSeries(expire_after=...)"
                    )
            raise TypeError(f"{ttl}: {expire}")
    if key is not None:
        raise TypeError(
            f"{name}.shard_key: bsonic leaves sharded time series collections out: shard the collection with "
            "the dict-level API (shardCollection with timeseries options), or leave out timeseries="
        )
    for klass in classes:
        schema = schema_of(klass)
        for spec in schema.declared.values():
            if spec.role in ("version", "updated_at"):
                what = "bsonic.version()" if spec.role == "version" else "bsonic.updated_at()"
                raise TypeError(
                    f"{klass.__name__}.{spec.name}: {what} changes on each update of a document, and MongoDB "
                    f"updates no single document of a time series collection: remove it"
                )
        for spec in schema.owned_files:
            raise TypeError(
                f"{klass.__name__}.{spec.name}: owns_files= reads the file ids of a document as it deletes it "
                f"(findAndModify), which MongoDB refuses on a time series collection (7.0: 166; 8.0 and later as a "
                f"retryable write): delete {name}'s files yourself, or leave out owns_files="
            )
        for spec in schema.delete_rules:
            rule = spec.info.on_delete
            if rule != "deny":
                raise TypeError(
                    f"{klass.__name__}.{spec.name}: on_delete={rule!r} writes {name}'s documents in the delete's "
                    "transaction, and MongoDB refuses the writes of many documents of a time series collection "
                    f'in one (263): declare on_delete="deny", or delete them yourself '
                    f"({name}.delete_many(client, ...)) before what they refer to"
                )


def _holds_ref_union(spec: Any, seen: frozenset[type]) -> bool:
    """Whether values of the type ``spec`` can hold a reference to one of several models, at any depth."""
    from bsonic.models import schema_of

    def in_kind(kind: Any) -> bool:
        # (A plain union lists its members' kinds: ("union", name, [kinds]).)
        if isinstance(kind, list):
            return any(in_kind(part) for part in kind)
        return isinstance(kind, tuple) and (kind[:1] == ("refs",) or any(in_kind(part) for part in kind))

    if in_kind(spec.kind):
        return True
    for document in spec.documents:
        if document not in seen and any(
            _holds_ref_union(field.type, seen | {document}) for field in schema_of(document).fields.values()
        ):
            return True
    return False


def _on_meta(index: DeclaredIndex, meta: str | None) -> bool:
    """Whether a TTL index's partial filter reads the meta field alone, as MongoDB requires on a time series collection.

    Every field it reads, through ``$and`` and ``$or``, must be the meta field or inside it.
    """
    read: list[str] = []
    _filter_fields(index.partial_filter or {}, read)
    return bool(read) and all(_under(path, meta) for path in read)


def _filter_fields(filter: Mapping[str, Any], into: list[str]) -> None:
    """The fields a partial filter reads, through ``$and`` and ``$or``."""
    for key, value in filter.items():
        if key in ("$and", "$or"):
            for part in value:
                _filter_fields(part, into)
        else:
            into.append(key)


def _under(path: str, meta: str | None) -> bool:
    """Whether a stored path is the meta field ``meta`` or inside it."""
    return meta is not None and (path == meta or path.startswith(f"{meta}."))


def _abstract(cls: type) -> bool:
    options = type.__getattribute__(cls, "__dict__").get("__bsonic_options__")
    return options is not None and options.abstract


def _owner(cls: type, field: str) -> type:
    """The class whose body declares ``field``."""
    infos = type.__getattribute__(cls, "__bsonic_infos__")
    owner = infos[field].owner
    return owner if isinstance(owner, type) else cls


def _entity_filter(klass: type, root: type) -> dict[str, Any] | None:
    """The partial filter that limits a subclass's indexes to its documents (``None`` for the root)."""
    if klass is root:
        return None
    hierarchy = [klass, *_subclasses(klass)]
    entities = sorted(
        {entity for item in hierarchy if (entity := type.__getattribute__(item, "__bsonic_options__").entity)}
    )
    if not entities:
        return None
    attribute = type.__getattribute__(root, "__bsonic_options__").type_attribute or "_type"
    return {attribute: {"$in": entities}}


def _stored(cls: type, dotted: str, where: str) -> tuple[str, Any]:
    """The stored path of a field name or a dotted path of ``cls``, and the path itself."""
    names = dotted.split(".")
    paths: Mapping[str, Any] = type.__getattribute__(cls, "__bsonic_paths__")
    if names[0] not in paths:
        close = difflib.get_close_matches(names[0], list(paths), n=1)
        hint = f"; did you mean {close[0]!r}?" if close else ""
        raise TypeError(f"{where}: {cls.__name__} has no field {names[0]!r}{hint}")
    path = paths[names[0]]
    for name in names[1:]:
        try:
            path = getattr(path, name)
        except (AttributeError, TypeError) as error:
            raise TypeError(f"{where}: {error}") from None
    return str(path), path


#: The forms of types stored as BSON arrays (``TypeSpec.form``).
_ARRAY_FORMS: Final = frozenset({"list", "tuple", "set", "frozenset"})
#: The BSON types of a value whose type is not known (``Any``, a codec's stored value): every type
#: but null and undefined, which a unique index takes for a missing value.
_VALUE_TYPES: Final = (
    "array",
    "binData",
    "bool",
    "date",
    "dbPointer",
    "decimal",
    "double",
    "int",
    "javascript",
    "javascriptWithScope",
    "long",
    "maxKey",
    "minKey",
    "object",
    "objectId",
    "regex",
    "string",
    "symbol",
    "timestamp",
)
#: What :func:`_types_when_absent` returns for an array whose elements' types are not known: its
#: elements may be arrays themselves (a codec that stores a list), which no ``$type`` but ``array``
#: matches, and ``array`` matches an empty array too. Its index takes the documents whose array
#: has a first element (``{"tags.0": {"$exists": true}}``), and ``contains()`` adds that condition.
NON_EMPTY: Final = "non-empty"


def _types_when_absent(cls: type, dotted: str) -> list[str] | str | None:
    """The BSON types of a unique key's values, when a document of the model can have none at its path.

    A unique index takes a document without a value at the path (the field missing or null, or
    an empty array on the way) for null, and allows that once. A document can have none when
    the field is optional or an array (which can be empty), or under an optional embedded
    document, an array, or a union of document classes (whose other members lack the field).
    The partial filter ``{path: {"$type": types}}`` leaves those documents out of the index;
    for an array, the types are its elements', which the index holds.

    A value whose types are not known (``Any``, or the value a codec stores) can be of any type
    but null: the filter names every other type (:data:`_VALUE_TYPES`). The elements of an array
    whose elements' types are not known may be arrays themselves: :data:`NON_EMPTY`.

    Returns:
        The types, :data:`NON_EMPTY`, or ``None`` when every document has a value.
    """
    names = dotted.split(".")
    path: Any = type.__getattribute__(cls, "__bsonic_paths__")[names[0]]
    absent = False
    for name in names[1:]:
        parent = path._type()
        absent = absent or parent is None or parent.nullable or _base(parent).form != "document"
        path = getattr(path, name)
    spec = path._type()
    elements = False
    if spec is not None:
        base = _base(spec)
        absent = absent or spec.nullable or base.form == "any"  # Any holds None too
        elements = base.form in _ARRAY_FORMS
        if elements:
            absent = True
            spec = base.element
    if not absent:
        return None
    if spec is None or "*" in spec.bson:
        return NON_EMPTY if elements else list(_VALUE_TYPES)
    kinds = sorted(spec.bson - {"null"})
    return kinds or None


def _stored_as_millis(cls: type, dotted: str) -> bool:
    """Whether the field at ``dotted`` stores its datetimes as epoch milliseconds (:class:`bsonic.EpochMillisCodec`)."""
    from bsonic._schema import epoch_millis

    names = dotted.split(".")
    path: Any = type.__getattribute__(cls, "__bsonic_paths__")[names[0]]
    for name in names[1:]:
        path = getattr(path, name)
    spec = path._type()
    return spec is not None and epoch_millis(spec)


def _base(spec: Any) -> Any:
    """The type of the values of ``X | None`` other than ``None``, or ``spec``."""
    while spec.form == "optional" and spec.inner is not None:
        spec = spec.inner
    return spec


def _resolve(
    cls: type, index: Index, where: str, scope: Mapping[str, Any] | None, indexed: Sequence[type] = ()
) -> DeclaredIndex:
    from bsonic.expressions import Condition, compile_filter

    _check_index(index, where)
    keys: list[tuple[str, int | str]] = []
    fields: list[str] = []
    partial: dict[str, Any] = {}
    types: dict[str, Any] = {}
    weights: dict[str, int] = {}
    text_paths: list[tuple[str, Any]] = []
    for field, kind in index.keys:
        stored, path = _stored(cls, field, where)
        keys.append((stored, kind))
        fields.append(field)
        if kind == "text":
            _check_text_field(cls, field, path, where)
            weights[stored] = (index.weights or {}).get(field, 1)
            text_paths.append((field, path))
        elif kind == "2dsphere":
            _check_geo_field(cls, field, path, where)
        kinds = _types_when_absent(cls, field) if index.unique else None
        if kinds == NON_EMPTY:
            # An array of elements of any type, arrays too: index the documents with a first element.
            partial[f"{stored}.0"] = {"$exists": True}
            types[stored] = NON_EMPTY
        elif kinds:
            # A unique index takes a document without a value for null, once: index those with one.
            partial[stored] = {"$type": kinds[0] if len(kinds) == 1 else kinds}
            types[stored] = partial[stored]["$type"]
    if index.expire_after is not None and keys[0][0] == "_id":  # the id, whatever its field's name
        raise TypeError(f"{where}: a TTL index cannot be on the id")
    if index.expire_after is not None and _stored_as_millis(cls, fields[0]):
        raise TypeError(
            f"{where}: a TTL index (expire_after=) expires documents by a BSON date, and {fields[0]} is stored as "
            "epoch milliseconds (bsonic.EpochMillisCodec()), which MongoDB never expires a document by: index a "
            "datetime field stored without the codec"
        )
    given = index.partial_filter
    if isinstance(given, Condition):
        given = _core.decode(_core.encode(compile_filter(given, cls)))  # plain values, as listIndexes returns them
    if given is not None:
        _check_partial(given, where)
        _check_null_filter(cls, given, where)
    parts: list[dict[str, Any]] = [dict(part) for part in (given, partial, scope) if part]
    merged: dict[str, Any] | None = None
    if len(parts) == 1:
        merged = parts[0]
    elif parts:
        merged = {}
        for part in parts:
            if merged.keys() & part.keys():
                merged = {"$and": parts}
                break
            merged.update(part)
    collation = dict(index.collation) if index.collation is not None else None
    name = index.name or _name(keys, merged, collation)
    expire = None if index.expire_after is None else int(index.expire_after)
    override = None
    if weights:
        override = _language_override(cls, index, where, indexed or (cls,), text_paths)
    return DeclaredIndex(
        name=name,
        keys=tuple(keys),
        fields=tuple(fields),
        unique=bool(index.unique),
        expire_after=expire,
        partial_filter=merged,
        collation=collation,
        hidden=bool(index.hidden),
        declared_by=where,
        model=cls,
        types=types,
        source=index,
        weights=weights or None,
        default_language=index.default_language if weights else None,
        language_override=override,
    )


def _check_text_field(cls: type, field: str, path: Any, where: str) -> None:
    """Refuses a text key on a field that holds no text: a text index holds the words of strings."""
    spec = path._type()
    if spec is None:
        return
    base = _base(spec)
    if base.form in _ARRAY_FORMS and base.element is not None:
        base = _base(base.element)
    if "*" in base.bson or "string" in base.bson:
        return
    raise TypeError(
        f"{where}: bsonic.text({field!r}) indexes words, and {cls.__name__}.{field} is {spec.name}: a text index "
        "holds the words of str fields (and of lists of str)"
    )


def _check_geo_field(cls: type, field: str, path: Any, where: str) -> None:
    """Refuses a ``2dsphere`` key on a field that holds no :mod:`bsonic.geo` values."""
    from bsonic.geo import GeometryCodec

    spec = path._type()
    if spec is None:
        return
    base = _base(spec)
    if base.form == "any":
        return
    kind = base.kind
    if isinstance(kind, tuple) and kind[0] == "codec" and isinstance(kind[3], GeometryCodec):
        return
    if base.form in _ARRAY_FORMS:
        raise TypeError(
            f"{where}: {cls.__name__}.{field} is {spec.name}, and MongoDB reads an array at a 2dsphere key as one "
            "coordinate pair: store one geometry (a geo.MultiPoint for several points), or index a field of "
            "embedded documents in the list (bsonic.geosphere('stops.location'))"
        )
    raise TypeError(
        f"{where}: bsonic.geosphere({field!r}) indexes GeoJSON values, and {cls.__name__}.{field} is {spec.name}: "
        "declare it as a bsonic.geo type (geo.Point, geo.Polygon, ..., or geo.Geometry for any of them)"
    )


def _language_override(
    cls: type, index: Index, where: str, indexed: Sequence[type], text_paths: Sequence[tuple[str, Any]]
) -> str | None:
    """The stored name of a text index's ``language_override=``, checked against the fields stored there.

    MongoDB reads each document's language from that field (``"language"`` by default), and the
    language of each embedded document on a text key's path from that field of it, and refuses to
    store a document whose value there is not a language it knows (such as ``"en-US"``, or null):
    a field stored there, in the classes whose documents the index holds (``indexed``: the class
    that declares it and its subclasses) and in the embedded documents along each text key's
    path, must hold only such languages (a ``Literal`` of them), or the index needs another
    ``language_override=``.
    """
    from bsonic._schema import schema_of
    from bsonic.expressions import _documents_of

    given = index.language_override
    stored = given
    if given is not None:
        paths: Mapping[str, Any] = type.__getattribute__(cls, "__bsonic_paths__")
        if given in paths:
            stored = str(paths[given])
    name = stored or "language"
    option = "language_override" if given is not None else "language_override (by default 'language')"
    for model in indexed:
        found = schema_of(model).by_stored.get(name)
        if found is not None:
            _check_language_field(model, found, where, f", the text index's {option}")
    seen: set[type] = set()
    for field, _ in text_paths:
        names = field.split(".")
        for depth in range(1, len(names)):
            prefix = ".".join(names[:depth])
            for model in indexed:
                try:
                    _, path = _stored(model, prefix, where)
                except TypeError:
                    continue
                for document in _documents_of(path._type()):
                    if document in seen:
                        continue
                    seen.add(document)
                    found = schema_of(document).by_stored.get(name)
                    if found is not None:
                        what = (
                            f" in the documents at {str(path)!r}, on the path of the text key {field!r}: the {option}"
                        )
                        _check_language_field(document, found, where, what)
    return stored


def _check_language_field(owner: type, found: Any, where: str, what: str) -> None:
    """Refuses a field where MongoDB reads a document's language that may hold another value."""
    spec = _base(found.type)
    literal = spec.literal
    if literal is not None and all(isinstance(value, str) and value.lower() in TEXT_LANGUAGES for value in literal):
        if found.type.nullable and not found.omit_none:
            raise TypeError(
                f"{where}: {owner.__name__}.{found.name} is stored as {found.stored!r}{what}, where MongoDB reads "
                "each document's language: it refuses to store a document whose value there is null. Leave None out "
                "of stored documents (field(store_none=False)), or declare the field without None"
            )
        return
    raise TypeError(
        f"{where}: {owner.__name__}.{found.name} is stored as {found.stored!r}{what}, where MongoDB reads each "
        "document's language: it refuses to store a document whose value there is no language it stems (such as "
        "'en-US'). Declare the field as a Literal of MongoDB's languages (Literal['english', 'french', ...]), or "
        "give the index another language_override="
    )


def _name(
    keys: list[tuple[str, int | str]], partial: Mapping[str, Any] | None, collation: Mapping[str, Any] | None
) -> str:
    """MongoDB's name of the keys, and 8 hex digits of a hash of the partial filter and collation, if any."""
    base = "_".join(f"{field}_{kind}" for field, kind in keys)
    if partial is None and collation is None:
        return base
    options = _core.encode({"partialFilterExpression": partial, "collation": collation})
    return f"{base}_{hashlib.blake2b(options, digest_size=4).hexdigest()}"


def _check_null_filter(cls: type, filter: Mapping[str, Any], where: str) -> None:
    """Refuses a partial filter that selects the nulls of a field that leaves ``None`` out (``store_none=False``).

    ``{"$type": "null"}`` matches a stored null, never a missing key, so the index would hold none of
    the documents it is meant for.
    """
    from bsonic._schema import schema_of

    for key, value in filter.items():
        if key == "$and":
            for part in value:
                _check_null_filter(cls, part, where)
        elif isinstance(value, Mapping) and value.get("$type") in ("null", 10, ["null"], [10]):
            spec = schema_of(cls).by_stored.get(key)
            if spec is not None and spec.omit_none:
                raise TypeError(
                    f"{where}: the partial filter selects the nulls of {key}, which leaves None out of documents "
                    "(store_none=False) and so has none: index the documents that have a value "
                    f'({{"{key}": {{"$exists": True}}}}), or keep the nulls with field(store_none=True)'
                )


def _check_partial(filter: Mapping[str, Any], where: str, depth: int = 0) -> None:
    for key, value in filter.items():
        if key in ("$and", "$or"):
            if depth > 0 and key == "$and":
                raise TypeError(f"{where}: a partial filter takes $and at its top level only")
            if not isinstance(value, list):
                raise TypeError(f"{where}: {key} takes a list of filters")
            for part in value:
                _check_partial(part, where, depth + 1)
        elif key.startswith("$"):
            raise TypeError(f"{where}: partial filters cannot use {key}")
        elif isinstance(value, Mapping) and any(str(operator).startswith("$") for operator in value):
            for operator, operand in value.items():
                if operator not in _PARTIAL_OPERATORS:
                    raise TypeError(
                        f"{where}: partial filters take equality, $exists: true, $gt, $gte, $lt, $lte, $type, $in, "
                        f"$and and $or, not {operator}"
                    )
                if operator == "$exists" and operand is not True:
                    raise TypeError(f"{where}: partial filters take $exists: true only")


def _shard_key_index(root: type, key: ShardKey, declared: list[DeclaredIndex]) -> list[DeclaredIndex]:
    """The index that supports the shard key, unless the id or a declared index does."""
    where = f"{root.__name__}.shard_key"
    stored = tuple((_stored(root, field, where)[0], kind) for field, kind in key.keys)
    if stored == (("_id", 1),):
        return []
    for index in declared:
        if index.partial_filter is None and index.collation is None and index.keys[: len(stored)] == stored:
            return []
    fields = tuple(field for field, _ in key.keys)
    name = _name(list(stored), None, None)
    return [DeclaredIndex(name=name, keys=stored, fields=fields, declared_by=where, model=root)]


def _check_collection(root: type, declared: list[DeclaredIndex]) -> None:
    names: dict[str, DeclaredIndex] = {}
    texts = [index for index in declared if index.text]
    if len(texts) > 1:
        raise TypeError(
            f"{texts[1].declared_by}: a collection has one text index, and {texts[0].declared_by} declares one "
            "already; declare one text index with every field a search reads"
        )
    for index in declared:
        other = names.get(index.name)
        if other is not None:
            raise TypeError(
                f"{index.declared_by}: the index {index.name} is declared twice (also by {other.declared_by}); "
                "remove one, or give one another name="
            )
        names[index.name] = index
    if len(declared) + 1 > MAX_INDEXES:
        raise TypeError(
            f"{root.__name__}: {len(declared)} indexes are declared on its collection; MongoDB allows {MAX_INDEXES} "
            "with the _id index"
        )
    key = shard_key_of(root)
    if key is not None:
        _check_unique_with_shard_key(root, key, declared)


def _check_unique_with_shard_key(root: type, key: ShardKey, declared: Iterable[DeclaredIndex]) -> None:
    """Refuses a unique index that does not start with the shard key of ``root``'s collection."""
    shard = [_stored(root, field, f"{root.__name__}.shard_key")[0] for field, _ in key.keys]
    for index in declared:
        if not index.unique:
            continue
        # A unique index whose fields start with the shard key's (hashed or not) keeps each key on one shard.
        prefix = [field for field, _ in index.keys[: len(shard)]]
        if prefix != shard:
            fields = ", ".join(field for field, _ in key.keys)
            raise TypeError(
                f"{index.declared_by}: MongoDB cannot enforce the unique index {index.name} across shards; a unique "
                f"index must start with the shard key ({fields}). Declare the index with the shard key's fields "
                "first, or drop unique=True and enforce it elsewhere"
            )


def index_named(cls: type, name: str) -> DeclaredIndex | None:
    """The declared index of a model's collection with this name, if there is one."""
    try:
        indexes = model_indexes(cls)
    except TypeError:
        return None
    return next((index for index in indexes if index.name == name), None)


def unique_types(cls: type) -> Mapping[str, Any] | None:
    """The ``$type`` conditions that equality conditions on a model's unique keys add, by stored path.

    A unique index on a key that a document can lack (an optional field, say) indexes only the
    documents with a value (its partial filter is on the value's types), and the query planner
    uses it only for a filter that implies that partial filter:
    ``{"handle": {"$eq": "ada", "$type": "string"}}`` does, while ``{"handle": {"$eq": "ada"}}``
    scans the collection. The condition changes no result for documents that fit the model.
    Built once per class.

    Returns:
        ``None`` while the collection's indexes cannot be resolved because a class that an
        annotation of one of its models names is not defined yet: ask again later.
    """
    namespace = type.__getattribute__(cls, "__dict__")
    found = namespace.get("__bsonic_unique_types__")
    if found is None:
        found = {}
        options = namespace.get("__bsonic_options__")
        if options is not None and options.is_model and not options.abstract:
            try:
                indexes = model_indexes(cls)
            except NameError:
                return None
            except TypeError:
                indexes = ()
            for index in indexes:
                if index.unique and index.types and (index.model is None or issubclass(cls, index.model)):
                    found.update(index.types)
        type.__setattr__(cls, "__bsonic_unique_types__", found)
    return found


def declared_index(cls: type, index: Index) -> DeclaredIndex | None:
    """How an :class:`~bsonic.Index` declared on a model (``Place.by_kind_rating``) is created, if it is one.

    A view's model declares no indexes: its reads use its source's (MongoDB takes their hints on a
    view), so an index of its source, or of the source's source, is one of the view's.
    """
    model: type | None = cls
    while model is not None:
        try:
            indexes = model_indexes(model)
        except TypeError:
            return None
        found = next((declared for declared in indexes if declared.source is index), None)
        if found is not None:
            return found
        model = type.__getattribute__(model, "__bsonic_options__").view_on
    return None


def undeclared_hint(cls: type) -> str:
    """The refusal of ``hint()`` of an :class:`~bsonic.Index` that :func:`declared_index` does not find on ``cls``."""
    sources: list[str] = []
    source = type.__getattribute__(cls, "__bsonic_options__").view_on
    while source is not None:
        sources.append(source.__name__)
        source = type.__getattribute__(source, "__bsonic_options__").view_on
    if not sources:
        return f"hint() takes an index declared on {cls.__name__} (or a base), its name, or its keys"
    return (
        f"hint() of the view {cls.__name__} takes an index declared on {' or '.join(sources)} (or a base), "
        "whose indexes its reads use, its name, or its keys"
    )


# ---- comparing with the collections ---------------------------------------------------------

#: The options MongoDB changes in place (``collMod``), which ``ensure_indexes(modify=True)`` applies.
_MODIFIABLE: Final = frozenset({"expireAfterSeconds", "hidden"})


def _same_keys(declared: Sequence[tuple[str, int | str]], existing: Mapping[str, Any]) -> bool:
    items = list(existing.items())
    if len(items) != len(declared):
        return False
    for (name, kind), (other, value) in zip(declared, items, strict=True):
        if name != other:
            return False
        if isinstance(kind, str) or isinstance(value, (str, bool)):
            if value != kind:
                return False
        elif float(value) != kind:
            return False
    return True


def _same_document(declared: Mapping[str, Any] | None, existing: Mapping[str, Any] | None) -> bool:
    """Whether a declared partial filter is the one that ``listIndexes`` lists.

    Both are compared as read back (:func:`_as_listed`), and the values of each ``$in`` in any
    order: the server takes ``{"$in": ["a", "b"]}`` and ``{"$in": ["b", "a"]}`` for the same
    filter (85 IndexOptionsConflict, "Index already exists with a different name").
    """
    if declared is None or existing is None:
        return declared is None and existing is None
    return _core.encode(_unordered_in(_as_listed(declared))) == _core.encode(_unordered_in(_as_listed(existing)))


def _as_listed(document: Mapping[str, Any]) -> dict[str, Any]:
    """``document`` as the server lists it back: decoded the way bsonic decodes its replies.

    Decoding is not the identity: a ``bsonic.Int64`` that fits in 32 bits is read back as an
    ``int``, which encodes as a 32-bit int. A declaration and what the server stores of it compare
    equal only in that one form.
    """
    return _core.decode(_core.encode(document))


def _unordered_in(value: Any) -> Any:
    """A filter with the values of each ``$in`` in an order of their own (that of their BSON)."""
    if isinstance(value, Mapping):
        return {
            key: sorted(item, key=lambda one: _core.encode({"": one}))
            if key == "$in" and isinstance(item, list)
            else _unordered_in(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_unordered_in(item) for item in value]
    return value


def _same_collation(declared: Mapping[str, Any] | None, existing: Mapping[str, Any] | None) -> bool:
    if declared is None or existing is None:
        return declared is None and (existing is None or existing.get("locale") == "simple")
    return all(existing.get(key) == value for key, value in declared.items())  # the server adds the defaults


def _listed_keys(keys: Sequence[tuple[str, int | str]]) -> list[tuple[str, int | str]]:
    """The key pattern ``listIndexes`` shows: a text index's text keys as ``_fts`` and ``_ftsx``."""
    listed: list[tuple[str, int | str]] = []
    for field, kind in keys:
        if kind != "text":
            listed.append((field, kind))
        elif ("_fts", "text") not in listed:
            listed.extend((("_fts", "text"), ("_ftsx", 1)))
    return listed


def _same_weights(declared: Mapping[str, int], existing: Any) -> bool:
    if not isinstance(existing, Mapping) or set(existing) != set(declared):
        return False
    return all(isinstance(value, (int, float)) and float(value) == declared[key] for key, value in existing.items())


def differences(declared: DeclaredIndex, existing: Mapping[str, Any]) -> list[str]:
    """What differs between a declared index and one that exists: ``"key"`` and option names."""
    found: list[str] = []
    if not _same_keys(_listed_keys(declared.keys), existing.get("key") or {}):
        found.append("key")
    if declared.weights is not None:
        if not _same_weights(declared.weights, existing.get("weights")):
            found.append("weights")
        if (declared.default_language or "english") != existing.get("default_language", "english"):
            found.append("default_language")
        if (declared.language_override or "language") != existing.get("language_override", "language"):
            found.append("language_override")
    if declared.unique != bool(existing.get("unique", False)):
        found.append("unique")
    expire = existing.get("expireAfterSeconds")
    if (declared.expire_after is None) != (expire is None) or (
        expire is not None and float(expire) != float(declared.expire_after or 0)
    ):
        found.append("expireAfterSeconds")
    if not _same_document(declared.partial_filter, existing.get("partialFilterExpression")):
        found.append("partialFilterExpression")
    if not _same_collation(declared.collation, existing.get("collation")):
        found.append("collation")
    if declared.hidden != bool(existing.get("hidden", False)):
        found.append("hidden")
    if existing.get("sparse"):
        found.append("sparse")
    return found


def _silence(index: DeclaredIndex, what: str) -> str:
    """How to silence a warning about ``index``."""
    if index.source is not None:
        return f", or silence the warning with allow={what!r} on the Index"
    return ", or silence the warning with warnings.filterwarnings('ignore', category=bsonic.IndexWarning)"


def _serves(longer: DeclaredIndex, shorter: DeclaredIndex) -> bool:
    """Whether every query that ``shorter`` supports is supported by ``longer`` (it starts with its keys)."""
    count = len(shorter.keys)
    if len(longer.keys) <= count:
        return False
    if longer.keys[:count] == shorter.keys:
        return True
    # One key of a b-tree index is read in either direction.
    (field, kind), (other, other_kind) = shorter.keys[0], longer.keys[0]
    return count == 1 and field == other and kind in (1, -1) and other_kind in (1, -1)


def lint_indexes(
    collection: str, declared: Sequence[DeclaredIndex], shard: tuple[tuple[str, int | str], ...] = ()
) -> list[IndexLint]:
    """What is wrong with the indexes a collection's models declare, which are created all the same.

    * ``id_prefix``: an index that starts with the id. The id is unique and indexed already, so
      no query needs the index to find a document by it, and the index costs every write.
      Hashed ids (shard keys) and the indexes that support the collection's shard key (``shard``,
      its stored keys: those it starts with, declared or added by bsonic) are left alone.
    * ``redundant``: an index whose keys another index starts with, with the same partial filter
      and collation: the longer one serves every query the shorter one does. Unique indexes
      (which enforce something), TTL indexes and hidden ones (a hidden index is being tried out
      for removal) are never redundant, and neither is an index beside a hidden one.
    """
    found: list[IndexLint] = []
    for index in declared:
        if index.declared_by.endswith(".shard_key"):
            continue  # the index bsonic adds for a shard key
        id_field = index.fields[0] if index.keys[0][0] == "_id" else None
        supports_shard_key = bool(shard) and index.keys[: len(shard)] == shard
        if (
            id_field is not None
            and index.keys[0][1] != "hashed"
            and not supports_shard_key
            and "id_prefix" not in _allowed(index)
        ):
            what = (
                "duplicates the index every collection has on the id"
                if len(index.keys) == 1
                else f"starts with the id ({id_field}), which is unique already, so no query needs this index to "
                "find a document by it, and it costs every write"
            )
            message = f"{index.declared_by}: the index {index.name} {what}; remove it" + _silence(index, "id_prefix")
            found.append(IndexLint(collection, index.name, "id_prefix", message))
            continue
        if index.unique or index.expire_after is not None or index.hidden or "redundant" in _allowed(index):
            continue
        if index.plugin:
            continue
        for other in declared:
            if (
                other is not index
                and not other.plugin
                and not other.hidden
                and other.partial_filter == index.partial_filter
                and other.collation == index.collation
                and other.expire_after is None
                and _serves(other, index)
            ):
                message = (
                    f"{index.declared_by}: the index {index.name} is redundant: {other.name} "
                    f"({other.declared_by}) starts with its keys and serves the same queries; remove it"
                ) + _silence(index, "redundant")
                found.append(IndexLint(collection, index.name, "redundant", message, other.name))
                break
    return found


def lint_rules(collection: str, model: type, declared: Sequence[DeclaredIndex]) -> list[IndexLint]:
    """The fields of the models of ``model``'s collection that declare a delete rule, and that no index starts with.

    A delete of a document they refer to looks for the documents that hold it by the field (each
    delete, for each rule): without an index, that is a scan of the collection. Hidden indexes
    do not count (the query planner ignores them); a partial one does. Nor does the meta field of
    a time series collection, which MongoDB indexes itself (with the time field) when it creates
    the collection.
    """
    from bsonic._delete_rules import held_by
    from bsonic._schema import schema_of

    found: list[IndexLint] = []
    root = collection_root(model)
    meta = timeseries_fields(root)[1] if type.__getattribute__(root, "__bsonic_options__").timeseries else None
    for rule in held_by(root):
        if rule.stored in ("_id", meta) or any(
            index.keys[0][0] == rule.stored and not index.hidden for index in declared
        ):
            continue
        name = f"{rule.stored}_1"
        holder = rule.holder()
        pydantic = holder is not None and schema_of(holder).pydantic is not None
        declare = "Annotated[..., bsonic.Indexed()]" if pydantic else "field(index=True)"
        message = (
            f"{rule.where} declares on_delete={rule.action!r}, and no index of {collection} starts with "
            f"{rule.stored}, so each delete of what it refers to reads the whole collection to apply the rule: declare "
            f"{declare} on it (or a bsonic.Index that starts with it), or silence the warning with "
            "warnings.filterwarnings('ignore', category=bsonic.IndexWarning)"
        )
        found.append(IndexLint(collection, name, "delete_rule", message))
    return found


def _shard_keys(model: type) -> tuple[tuple[str, int | str], ...]:
    """The stored keys of the shard key of a model's collection that an index of its own supports.

    Empty when it has none, and for the id alone (ascending), which the ``_id_`` index supports.
    """
    key = shard_key_of(model)
    if key is None:
        return ()
    root = collection_root(model)
    stored = tuple((_stored(root, field, f"{root.__name__}.shard_key")[0], kind) for field, kind in key.keys)
    return () if stored == (("_id", 1),) else stored  # the _id_ index supports that: no other index does


def _allowed(index: DeclaredIndex) -> tuple[str, ...]:
    return index.source.allow if index.source is not None else ()


@dataclass(slots=True)
class _CollectionPlan:
    collection: Collection
    create: list[DeclaredIndex]
    modify: list[tuple[DeclaredIndex, list[str]]]
    adopted: list[IndexEntry]
    unchanged: list[IndexEntry]
    undeclared: list[IndexEntry]
    lint: list[IndexLint] = dc_field(default_factory=list)
    #: Whether pre- and post-images are to be turned on, and whether the collection exists.
    images: bool = False
    exists: bool = True
    #: The view the collection is declared to be (``create``'s ``viewOn`` and ``pipeline``), if any.
    view: Mapping[str, Any] | None = None
    #: The time series collection it is declared to be (``create``'s ``timeseries`` and
    #: ``expireAfterSeconds``), if any.
    timeseries: Mapping[str, Any] | None = None
    #: Whether the view or the time series collection is to be created, and the options of it to
    #: change in place (``collMod``, with ``change``).
    create_collection: bool = False
    modify_collection: tuple[str, ...] = ()
    change: Mapping[str, Any] | None = None

    @property
    def kind(self) -> Literal["view", "timeseries"]:
        return "view" if self.view is not None else "timeseries"

    @property
    def described(self) -> str:
        """The declared kind of the collection, for messages: ``"the view app.x"``."""
        kind = "view" if self.view is not None else "time series collection"
        return f"the {kind} {self.collection.full_name}"


#: The collection option that keeps pre- and post-images for change streams.
_IMAGES: Final = "changeStreamPreAndPostImages"


async def _collection_info(collection: Collection) -> Mapping[str, Any] | None:
    """The collection's entry of ``listCollections`` (its options), ``None`` when it does not exist."""
    reply = await collection.database.command(
        {"listCollections": 1, "filter": {"name": {"$eq": collection.name}}, "nameOnly": False}
    )
    batch = (reply.get("cursor") or {}).get("firstBatch") or []
    return batch[0] if batch else None


async def _collection_infos(collections: Sequence[Collection]) -> dict[str, Mapping[str, Any]]:
    """The entries of ``listCollections`` of ``collections`` that exist, by full name.

    One command for each database: the kind of each (a view, a time series collection, a plain
    one) and its options, which are read before its indexes (``listIndexes`` refuses a view).
    """
    databases: dict[str, tuple[Collection, list[str]]] = {}
    for collection in collections:
        databases.setdefault(collection.database.name, (collection, []))[1].append(collection.name)
    found: dict[str, Mapping[str, Any]] = {}
    for first, names in databases.values():
        database = first.database
        reply = await database.command({"listCollections": 1, "filter": {"name": {"$in": names}}, "nameOnly": False})
        cursor = reply.get("cursor") or {}
        for entry in cursor.get("firstBatch") or []:
            found[f"{database.name}.{entry['name']}"] = entry
        if cursor.get("id"):  # never seen (servers answer it in one batch): read the rest one by one
            for collection in collections:
                if collection.database.name == database.name and collection.full_name not in found:
                    info = await _collection_info(collection)
                    if info is not None:
                        found[collection.full_name] = info
    return found


def _kind_of(info: Mapping[str, Any]) -> str:
    """What a ``listCollections`` entry is, for messages: ``"a view"``, ``"a time series collection"``."""
    kind = info.get("type", "collection")
    return {"view": "a view", "timeseries": "a time series collection"}.get(kind, f"{with_article(kind)}")


def _not_plain(collection: Collection, group: Sequence[type], info: Mapping[str, Any]) -> Exception:
    """The refusal of models that declare a plain collection where a view or a time series collection exists."""
    from bsonic.errors import CollectionMismatchError

    name = collection.full_name
    model = collection_root(group[0]).__name__
    options = info.get("options") or {}
    if info.get("type") == "view":
        what = (
            f"{name} is a view of {collection.database.name}.{options.get('viewOn')}, and {model} declares a "
            "collection: MongoDB keeps no indexes of a view and writes none of its documents; declare the model a "
            "view (view_on= and pipeline=) to read it, or give it another collection="
        )
    else:
        series = options.get("timeseries") or {}
        fields = f"its time field stored as {series.get('timeField')!r}"
        if series.get("metaField") is not None:
            fields += f" and its meta field as {series.get('metaField')!r}"
        what = (
            f"{name} is a time series collection, and {model} declares a plain collection: MongoDB refuses most "
            f"writes of a plain model there; declare timeseries=bsonic.TimeSeries(...) on the model ({fields}), "
            "or give it another collection="
        )
    return CollectionMismatchError(what, collection=name, options=("type",))


def _entry(collection: Collection, name: str, keys: Any) -> IndexEntry:
    return IndexEntry(collection.full_name, name, dict(keys))


async def _plans(client: Client, models: Sequence[type], *, modify: bool) -> list[_CollectionPlan]:
    """What ``ensure_indexes`` does for each collection of ``models``.

    Raises:
        IndexConflictError: An index exists with other keys or options than declared, or a
            declared text index differs from the collection's text index of another name, before
            anything is changed.
    """
    from bsonic.errors import IndexConflictError

    # The models of each collection, one of each hierarchy: a subclass's indexes are its root's
    # (model_indexes() of either has them all), and unrelated models may share a collection.
    groups: dict[str, tuple[Collection, list[type]]] = {}
    for model in models:
        collection = client.model(model).collection
        _, group = groups.setdefault(collection.full_name, (collection, []))
        if all(collection_root(other) is not collection_root(model) for other in group):
            group.append(model)
    # Every declaration is read and checked before anything is listed or created.
    declarations = [(collection, group, _merged(collection.full_name, group)) for collection, group in groups.values()]
    views = {collection.full_name: _declared_view(client, collection, group) for collection, group, _ in declarations}
    series = {collection.full_name: _declared_timeseries(collection, group) for collection, group, _ in declarations}
    # What exists under each name, and of which kind, before any index is listed: listIndexes refuses
    # a view, and a time series collection's indexes are no plain model's.
    infos = await _collection_infos([collection for collection, _, _ in declarations])
    plans: list[_CollectionPlan] = []
    for collection, group, declared in declarations:
        info = infos.get(collection.full_name)
        view = views[collection.full_name]
        if view is not None:
            # A view has no indexes (listIndexes refuses it): its kind and its options are all there is.
            plan = _CollectionPlan(collection, [], [], [], [], [], view=view)
            _plan_view(plan, info, modify=modify)
            plans.append(plan)
            continue
        plan = _CollectionPlan(collection, [], [], [], [], [], timeseries=series[collection.full_name])
        if plan.timeseries is not None:
            # Before its indexes: createIndexes would create a plain collection.
            _plan_timeseries(plan, info, modify=modify)
        elif info is not None and info.get("type", "collection") != "collection":
            raise _not_plain(collection, group, info)
        plan.exists = info is not None
        existing = {index["name"]: index for index in await collection.list_indexes()} if plan.exists else {}
        if plan.create_collection and plan.timeseries is not None:
            existing.update(_created_with(plan.timeseries))  # the index the collection comes with
        shard_keys = next((keys for model in group if (keys := _shard_keys(model))), ())
        plan.lint = lint_indexes(collection.full_name, declared, shard_keys)
        for model in group:
            plan.lint.extend(lint_rules(collection.full_name, model, declared))
        if any(type.__getattribute__(model, "__bsonic_options__").change_stream_images for model in group):
            options = (info or {}).get("options") or {}
            plan.images = (options.get(_IMAGES) or {}).get("enabled") is not True
        claimed: set[str] = {"_id_"}
        for index in declared:
            found = existing.get(index.name)
            if found is not None:
                claimed.add(index.name)
                differ = differences(index, found)
                if not differ:
                    plan.unchanged.append(_entry(collection, index.name, index.keys))
                    continue
                fixed = [option for option in differ if option not in _MODIFIABLE]
                if index.text and fixed and _is_text(found):
                    raise _text_conflict(collection, index, f"exists with other {', '.join(differ)}", index.name)
                if fixed or not modify:
                    how = (
                        "declare it under another name, build it, then drop the old one"
                        if fixed
                        else "ensure_indexes(modify=True) changes it in place"
                    )
                    raise IndexConflictError(
                        f"{collection.full_name}: the index {index.name} ({index.declared_by}) exists with other "
                        f"{', '.join(differ)}; {how}",
                        collection=collection.full_name,
                        index=index.name,
                    )
                plan.modify.append((index, differ))
                continue
            names = {item.name for item in declared}
            same = next(
                (
                    name
                    for name, other in existing.items()
                    if name not in claimed and name not in names and not differences(index, other)
                ),
                None,
            )
            if same is not None:
                claimed.add(same)
                plan.adopted.append(_entry(collection, same, index.keys))
                continue
            if index.text:
                # MongoDB refuses a second text index (67), or one with the same key pattern (85).
                old = next((name for name, other in existing.items() if _is_text(other)), None)
                if old is not None:
                    differ = ", ".join(differences(index, existing[old]))
                    raise _text_conflict(
                        collection, index, f"differs from the text index {old} that exists (other {differ})", old
                    )
            plan.create.append(index)
        for name, other in existing.items():
            if name not in claimed:
                plan.undeclared.append(_entry(collection, name, other.get("key") or {}))
        plans.append(plan)
    return plans


#: The collation that compares strings by their bytes, the only one a view's reads take (bsonic
#: creates views without a collation of their own).
SIMPLE_COLLATION: Final = {"locale": "simple"}

#: What MongoDB does with a text search of a view.
VIEW_TEXT_SEARCH: Final = (
    "refuses text_search() on a view (27 in a find, 17313 in an aggregation after the view's stages), whose text "
    "index is its source's"
)

#: What MongoDB does with a read of a view in another collation.
VIEW_COLLATION: Final = "refuses a read in another collation than the view's (167), which is the simple one"


def view_refusal(model: type, what: str) -> str | None:
    """Why a read of ``model`` cannot take ``what``, if ``model`` is a view's (``view_on=``); else ``None``.

    ``what`` says what MongoDB does: ``"refuses a collation other than the view's (167)"``. The
    refusal names the collection model the view reads in the end, through views of views.
    """
    options = type.__getattribute__(model, "__bsonic_options__")
    if options.view_on is None:
        return None
    source = options.view_on
    while (further := type.__getattribute__(source, "__bsonic_options__").view_on) is not None:
        source = further
    return (
        f"{model.__name__} is a view of {options.view_on.__name__}'s collection, and MongoDB {what}: query "
        f"{source.__name__} (client.model({source.__name__}).find(...)) with it"
    )


#: The stages that write, which MongoDB refuses in a view's pipeline (167).
_WRITING_STAGES: Final = ("$out", "$merge")


def refuse_writing_stages(where: str, source: str, stages: Sequence[Mapping[str, Any]]) -> None:
    """Refuses a view's pipeline with a stage that writes (``$out``, ``$merge``), which MongoDB refuses (167)."""
    for stage in stages:
        written = next((name for name in _WRITING_STAGES if name in stage), None)
        if written is not None:
            raise TypeError(
                f"{where}: the view's pipeline has a {written} stage, which writes, and MongoDB refuses a view whose "
                f"pipeline writes (167): leave it out of the view, and write with an aggregation of {source} "
                f"(client.model({source}).aggregate().stage(bsonic.raw_pipeline([...])))"
            )


def _declared_view(client: Client, collection: Collection, group: Sequence[type]) -> dict[str, Any] | None:
    """The view that the models of one collection declare (``create``'s ``viewOn`` and ``pipeline``), if any.

    Raises:
        TypeError: Models of the collection that do not all declare the view, a pipeline function
            that does not return an aggregation of its source, or one with options a view cannot
            keep.
        ConfigurationError: The client maps the view and its source to different databases.
    """
    from bsonic.aggregation import BUILDING_VIEW, Aggregation
    from bsonic.errors import ConfigurationError
    from bsonic.expressions import RawPipeline

    roots = [collection_root(model) for model in group]
    viewed = [root for root in roots if type.__getattribute__(root, "__bsonic_options__").view_on is not None]
    if not viewed:
        return None
    root = viewed[0]
    if len(roots) > 1:
        other = next(item for item in roots if item is not root)
        raise TypeError(
            f"{root.__name__} declares {collection.full_name} a view, and {other.__name__} declares the same "
            "collection: a view's documents are its source's; give one of them another collection="
        )
    options = type.__getattribute__(root, "__bsonic_options__")
    source = client.model(options.view_on)
    if source.collection.database.name != collection.database.name:
        raise ConfigurationError(
            f"{root.__name__} is a view of {options.view_on.__name__}'s collection, which this client stores in the "
            f"database {source.collection.database.name!r}, and the view in {collection.database.name!r}: MongoDB "
            "reads a view's source in the view's own database"
        )
    aggregation = source.aggregate()
    declared = options.pipeline
    # The subclasses of polymorphic models whose entities the pipeline names: the source's, and
    # those that its lookup() stages read (recorded while the function builds them).
    scoped: list[type] = [options.view_on] if source._scope is not None else []
    if isinstance(declared, RawPipeline):
        aggregation = aggregation.stage(declared)
    elif declared is not None:
        building = BUILDING_VIEW.set(scoped)
        try:
            built = declared(aggregation)
        finally:
            BUILDING_VIEW.reset(building)
        if not isinstance(built, Aggregation) or built._repository.model_class is not options.view_on:
            raise TypeError(
                f"{root.__name__}'s pipeline= returned {type(built).__name__}: it takes the aggregation of "
                f"{options.view_on.__name__} and returns it with the view's stages "
                f"(pipeline=lambda {options.view_on.__name__.lower()}s: {options.view_on.__name__.lower()}s.match(...))"
            )
        kept = [
            name
            for name, value in (("let()", built._let), ("hint()", built._hint), ("collation()", built._collation))
            if value is not None
        ]
        if kept:
            raise TypeError(
                f"{root.__name__}'s pipeline= sets {', '.join(kept)}, which a view does not keep (MongoDB stores "
                "its stages only): give the values in the stages"
            )
        aggregation = built
    for model in dict.fromkeys(scoped):
        _refuse_entities_elsewhere(root, model)
    pipeline = aggregation._pipeline()
    refuse_writing_stages(root.__name__, options.view_on.__name__, pipeline)
    return {"viewOn": source.collection.name, "pipeline": pipeline}


def _refuse_entities_elsewhere(view: type, model: type) -> None:
    """Refuses a view whose pipeline names the entities of ``model`` if a process may know others.

    A read of a subclass of a polymorphic model matches the entities of the subclass and of its
    own subclasses that the process has imported (``{"_type": {"$in": [...]}}``); a view stores
    that list on the server, where every process compares it with its own (issue #388). It is the
    same everywhere only when every subclass that declares an entity is in the module of
    ``model``, which any process that builds the pipeline imports.

    Raises:
        TypeError: A subclass of ``model`` with an entity is declared in another module.
    """
    from bsonic._schema import subclasses

    module = model.__module__
    elsewhere = next(
        (
            klass
            for klass in subclasses(model)
            if klass.__module__ != module and type.__getattribute__(klass, "__bsonic_options__").entity is not None
        ),
        None,
    )
    if elsewhere is None:
        return
    root = collection_root(model)
    attribute = type.__getattribute__(root, "__bsonic_options__").type_attribute or "_type"
    raise TypeError(
        f"{view.__name__}'s pipeline reads {model.__name__} documents, which it matches by the entities of "
        f"{model.__name__} and of its subclasses ({attribute!r} $in [...]), and {elsewhere.__name__} is declared in "
        f"another module ({elsewhere.__module__}) than {model.__name__} ({module}): a process that does not import "
        "it would build another pipeline than the one the view stores, and the view would show other documents. "
        f"Declare {model.__name__}'s subclasses in its module, or read {root.__name__} and match the entities in "
        f"the pipeline (bsonic.raw_pipeline([{{'$match': {{{attribute!r}: {{'$in': [...]}}}}}}]))"
    )


def _declared_timeseries(collection: Collection, group: Sequence[type]) -> dict[str, Any] | None:
    """The time series collection that the models of one collection declare (``create``'s options), if any.

    Raises:
        TypeError: Models of the collection that do not all declare it the same.
    """
    roots = [collection_root(model) for model in group]
    declared = [(root, _timeseries_options(root)) for root in roots]
    found = next(((root, create) for root, create in declared if create is not None), None)
    if found is None:
        return None
    root, create = found
    for other, other_create in declared:
        if other is not root and other_create != create:
            raise TypeError(
                f"{root.__name__} declares {collection.full_name} a time series collection, and {other.__name__} "
                "declares the same collection otherwise: declare the same timeseries= (the same time and meta "
                "fields, granularity or bucket span, and expiry) on both, or give one of them another collection="
            )
    return create


def _timeseries_options(root: type) -> dict[str, Any] | None:
    """``create``'s options of the time series collection ``root`` declares (``None``: none)."""
    series: TimeSeries | None = type.__getattribute__(root, "__bsonic_options__").timeseries
    if series is None:
        return None
    time, meta = timeseries_fields(root)
    options: dict[str, Any] = {"timeField": time}
    if meta is not None:
        options["metaField"] = meta
    if series.bucket_max_span is not None:
        options["bucketMaxSpanSeconds"] = series.bucket_max_span
        options["bucketRoundingSeconds"] = series.bucket_max_span
    else:
        options["granularity"] = series.granularity or "seconds"
    create: dict[str, Any] = {"timeseries": options}
    if series.expire_after is not None:
        create["expireAfterSeconds"] = series.expire_after
    return create


def _plan_timeseries(plan: _CollectionPlan, info: Mapping[str, Any] | None, *, modify: bool) -> None:
    """Compares the time series collection that ``plan`` declares with ``info``, what exists of its collection.

    Raises:
        CollectionMismatchError: The name holds a collection of another kind, or a time series
            collection with other time or meta fields, a finer granularity, a shorter bucket
            span, or a granularity whose span or rounding is shorter than the bucket span of its
            own (which MongoDB cannot change), or another expiry, granularity or span (without
            ``modify``).
    """
    from bsonic.errors import CollectionMismatchError

    collection, declared = plan.collection, plan.timeseries
    assert declared is not None
    if info is None:
        plan.exists = False
        plan.create_collection = True
        return
    name = collection.full_name
    if info.get("type") != "timeseries":
        what = (
            "drop or rename it"
            if info.get("type") == "view"
            else "copy its documents into a new time series collection and drop or rename this one"
        )
        raise CollectionMismatchError(
            f"{name} is declared a time series collection, and {_kind_of(info)} of that name exists: MongoDB "
            f"cannot turn it into one; {what}, or give the model another collection=",
            collection=name,
            options=("type",),
        )
    options = info.get("options") or {}
    existing = options.get("timeseries") or {}
    wanted = declared["timeseries"]
    fixed = [key for key in ("timeField", "metaField") if existing.get(key) != wanted.get(key)]
    changed: list[str] = []
    change: dict[str, Any] = {}
    if "granularity" in wanted:
        granularity = wanted["granularity"]
        if existing.get("granularity") != granularity:
            current = existing.get("granularity")
            coarser = (
                _GRANULARITIES.index(granularity) > _GRANULARITIES.index(current)
                if current in _GRANULARITIES
                else GRANULARITY_SPANS[granularity] >= (existing.get("bucketMaxSpanSeconds") or 0)
                and _GRANULARITY_ROUNDINGS[granularity] >= (existing.get("bucketRoundingSeconds") or 0)
            )
            (changed if coarser else fixed).append("granularity")
            change["timeseries"] = {"granularity": granularity}
    else:
        span = wanted["bucketMaxSpanSeconds"]
        if existing.get("granularity") is not None or existing.get("bucketMaxSpanSeconds") != span:
            longer = span >= (existing.get("bucketMaxSpanSeconds") or 0)
            (changed if longer else fixed).append("bucketMaxSpanSeconds")
            change["timeseries"] = {"bucketMaxSpanSeconds": span, "bucketRoundingSeconds": span}
    expire = declared.get("expireAfterSeconds")
    if options.get("expireAfterSeconds") != expire:
        changed.append("expireAfterSeconds")
        change["expireAfterSeconds"] = expire if expire is not None else "off"
    if fixed:
        found = ", ".join(
            f"{key} {existing.get(key)!r}"
            if key != "granularity" or "granularity" in existing
            else ", ".join(f"{option} {existing.get(option)!r}" for option in _SPAN_OPTIONS)
            for key in fixed
            if key in existing or key in wanted
        )
        raise CollectionMismatchError(
            f"{name}: the time series collection exists with another {' and '.join(fixed)} than its model declares "
            f"({found}), which MongoDB cannot change (it makes a granularity coarser and a bucket span longer "
            "only, and a bucket span of its own a granularity only where the granularity's span and rounding "
            "are at least as long: "
            + ", ".join(
                f"{granularity} {GRANULARITY_SPANS[granularity]} s and {_GRANULARITY_ROUNDINGS[granularity]} s"
                for granularity in _GRANULARITIES
            )
            + "): copy its documents into a new time series collection, or declare what exists",
            collection=name,
            options=fixed,
        )
    if changed and not modify:
        raise CollectionMismatchError(
            f"{name}: the time series collection exists with another {' and '.join(changed)} than its model "
            "declares; ensure_indexes(modify=True) changes it in place (collMod)",
            collection=name,
            options=changed,
        )
    plan.modify_collection = tuple(changed)
    plan.change = change or None


def _created_with(create: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """The index that MongoDB creates with a time series collection of ``create``'s options, by name, as listed.

    A collection with a meta field gets ``{meta: 1, time: 1}`` (``<meta>_1_<time>_1``): a declared
    index of those keys under another name is that one (``createIndexes`` would refuse it beside
    it, 85), and one of that name exists already.
    """
    options = create["timeseries"]
    meta = options.get("metaField")
    if meta is None:
        return {}
    time = options["timeField"]
    name = f"{meta}_1_{time}_1"
    return {name: {"v": 2, "key": {meta: 1, time: 1}, "name": name}}


#: The granularities of time series collections, finest first (MongoDB makes them coarser only).
_GRANULARITIES: Final = ("seconds", "minutes", "hours")
#: The options of a bucket span of a time series collection's own.
_SPAN_OPTIONS: Final = ("bucketMaxSpanSeconds", "bucketRoundingSeconds")


def _plan_view(plan: _CollectionPlan, info: Mapping[str, Any] | None, *, modify: bool) -> None:
    """Compares the view that ``plan`` declares with ``info``, what exists of its collection.

    Raises:
        CollectionMismatchError: The name holds a collection that is not a view, or the view reads
            another source or through another pipeline (without ``modify``).
    """
    from bsonic.errors import CollectionMismatchError

    collection, view = plan.collection, plan.view
    assert view is not None
    if info is None:
        plan.exists = False
        plan.create_collection = True
        return
    if info.get("type") != "view":
        raise CollectionMismatchError(
            f"{collection.full_name} is declared a view of {collection.database.name}.{view['viewOn']}, and "
            f"{_kind_of(info)} of that name exists: MongoDB cannot turn it into a view; rename or "
            "drop it (its documents with it), or give the view another collection=",
            collection=collection.full_name,
            options=("type",),
        )
    options = info.get("options") or {}
    differ = []
    if options.get("viewOn") != view["viewOn"]:
        differ.append("viewOn")
    # Compared as read back: the declared pipeline as the server would list it (a small Int64 is an int).
    if _core.encode(_as_listed({"pipeline": list(options.get("pipeline") or [])})) != _core.encode(
        _as_listed({"pipeline": list(view["pipeline"])})
    ):
        differ.append("pipeline")
    if differ and not modify:
        raise CollectionMismatchError(
            f"{collection.full_name}: the view exists with another {' and '.join(differ)} than its model declares; "
            "ensure_indexes(modify=True) changes it in place (collMod)",
            collection=collection.full_name,
            options=differ,
        )
    plan.modify_collection = tuple(differ)


def _is_text(existing: Mapping[str, Any]) -> bool:
    """Whether an index that ``listIndexes`` lists is a text index."""
    return (existing.get("key") or {}).get("_fts") == "text"


def _text_conflict(collection: Collection, index: DeclaredIndex, what: str, old: str) -> IndexConflictError:
    """The refusal of a declared text index that differs from the collection's text index ``old``.

    A collection has one text index, so it cannot be built beside the old one under another name:
    the old one is dropped first.
    """
    from bsonic.errors import IndexConflictError

    return IndexConflictError(
        f"{collection.full_name}: the text index {index.name} ({index.declared_by}) {what}; a collection has one "
        f"text index: drop {old} first (`Collection.drop_index({old!r})`; text searches fail until the new one "
        "is built), then ensure_indexes() builds the declared one",
        collection=collection.full_name,
        index=index.name,
    )


def _merged(collection: str, models: Sequence[type]) -> tuple[DeclaredIndex, ...]:
    """The indexes that the models of one collection declare, from unrelated hierarchies.

    An index that two of them declare alike is one index; one name with other keys or options is
    refused, as two indexes of one name in a hierarchy are when its classes are created.

    Raises:
        TypeError: Two declarations of one name that differ, two text indexes, two shard keys, a
            unique index that does not start with the shard key, or more indexes than MongoDB allows.
    """
    if len(models) == 1:
        return model_indexes(models[0])
    names: dict[str, DeclaredIndex] = {}
    for model in models:
        for index in model_indexes(model):
            other = names.get(index.name)
            if other is None:
                names[index.name] = index
            elif replace(other, fields=(), declared_by="") != replace(index, fields=(), declared_by=""):
                raise TypeError(
                    f"{index.declared_by}: the index {index.name} of {collection} is declared twice (also by "
                    f"{other.declared_by}) with other keys or options; declare it alike in both models, or give "
                    "one another name="
                )
    texts = [index for index in names.values() if index.text]
    if len(texts) > 1:
        raise TypeError(
            f"{texts[1].declared_by}: a collection has one text index, and {texts[0].declared_by} declares one "
            f"already on {collection}; declare one text index with every field a search reads, alike in both models"
        )
    if texts:
        _check_language_fields(collection, texts[0], models)
    # A collection has one shard key, and each unique index of every model must start with it.
    sharded: tuple[type, ShardKey, tuple[tuple[str, int | str], ...]] | None = None
    for model in models:
        root = collection_root(model)
        key = shard_key_of(root)
        if key is None:
            continue
        stored = tuple((_stored(root, field, f"{root.__name__}.shard_key")[0], kind) for field, kind in key.keys)
        if sharded is None:
            sharded = (root, key, stored)
        elif stored != sharded[2]:
            raise TypeError(
                f"{root.__name__}.shard_key: {collection} has one shard key, and {sharded[0].__name__}.shard_key "
                "declares another; declare it alike in both models, or in one of them only"
            )
    if sharded is not None:
        _check_unique_with_shard_key(sharded[0], sharded[1], names.values())
    if len(names) + 1 > MAX_INDEXES:
        shown = ", ".join(model.__name__ for model in models)
        raise TypeError(
            f"{shown}: {len(names)} indexes are declared on their collection {collection}; MongoDB allows "
            f"{MAX_INDEXES} with the _id index"
        )
    return tuple(names.values())


def _check_language_fields(collection: str, text: DeclaredIndex, models: Sequence[type]) -> None:
    """Refuses a field at the text index's language override in the models of the collection that do not declare it.

    MongoDB reads the language of every document of the collection from that field, the documents
    of an unrelated model too; the hierarchy that declares the index was checked as its classes
    were created.
    """
    from bsonic._schema import schema_of

    name = text.language_override or "language"
    option = "language_override" if text.language_override is not None else "language_override (by default 'language')"
    declaring = collection_root(text.model) if text.model is not None else None
    for model in models:
        root = collection_root(model)
        if root is declaring:
            continue
        for klass in [root, *(other for other in _subclasses(root) if not _abstract(other))]:
            found = schema_of(klass).by_stored.get(name)
            if found is not None:
                what = f", the text index's {option} on {collection}"
                _check_language_field(klass, found, text.declared_by, what)


def _report(plans: Sequence[_CollectionPlan]) -> IndexReport:
    return IndexReport(
        created=tuple(_entry(plan.collection, index.name, index.keys) for plan in plans for index in plan.create),
        adopted=tuple(entry for plan in plans for entry in plan.adopted),
        modified=tuple(_entry(plan.collection, index.name, index.keys) for plan in plans for index, _ in plan.modify),
        unchanged=tuple(entry for plan in plans for entry in plan.unchanged),
        undeclared=tuple(entry for plan in plans for entry in plan.undeclared),
        change_stream_images=tuple(plan.collection.full_name for plan in plans if plan.images),
        warnings=tuple(lint for plan in plans for lint in plan.lint),
        created_collections=tuple(
            CollectionEntry(plan.collection.full_name, plan.kind) for plan in plans if plan.create_collection
        ),
        modified_collections=tuple(
            CollectionEntry(plan.collection.full_name, plan.kind, plan.modify_collection)
            for plan in plans
            if plan.modify_collection
        ),
    )


def _warn(plans: Sequence[_CollectionPlan], stacklevel: int) -> None:
    """Gives the lint of ``plans`` as :class:`IndexWarning` warnings, at the caller of ``ensure_indexes()``.

    ``stacklevel`` counts from the function that calls this one, as ``warnings.warn()``'s does.
    """
    for plan in plans:
        for lint in plan.lint:
            warnings.warn(lint.message, IndexWarning, stacklevel=stacklevel + 1)


def _models_of(models: Sequence[type], module: str | Sequence[str] | None) -> Sequence[type]:
    """``models``, or every declared model (of ``module``) when none are given."""
    if models:
        if module is not None:
            raise TypeError("give models or module=, not both")
        return models
    return declared_models(module=module)


async def plan_indexes(
    client: Client, models: Sequence[type], *, module: str | Sequence[str] | None = None
) -> IndexReport:
    """What :func:`ensure_indexes` would do, without changing anything."""
    models = _models_of(models, module)
    with client._model_span(models[0] if len(models) == 1 else None, "plan_indexes"):
        plans = await _plans(client, models, modify=True)
        _warn(plans, 3)  # plan_indexes <- Client.plan_indexes <- the caller
        return _report(plans)


async def verify_indexes(
    client: Client, models: Sequence[type], *, module: str | Sequence[str] | None = None, strict: bool = False
) -> IndexReport:
    """What :func:`plan_indexes` reports, after refusing the indexes that are missing (nothing is changed).

    Raises:
        ConfigurationError: There are no models to check, or a module of ``module=`` defines none.
        MissingIndexError: A unique or TTL index is missing, or a TTL differs from the declared one
            (``strict=True``: any declared index is missing, or differs).
        IndexConflictError: An index exists with other keys or options than declared.
    """
    from bsonic.errors import ConfigurationError, MissingIndexError

    models = _models_of(models, module)
    # A check that found nothing to check must not pass: a module that is not imported, or misspelled,
    # each of the modules given (one misspelled among several as well).
    empty = (
        [name for name in ((module,) if isinstance(module, str) else module) if not declared_models(module=name)]
        if module is not None
        else []
    )
    if not models or empty:
        where = f" in module {', '.join(map(repr, empty))}" if empty else " (no model class has been defined)"
        raise ConfigurationError(
            f"verify_indexes(): no models found{where}: import the modules that define the models before the "
            "check, or name the models"
        )
    with client._model_span(models[0] if len(models) == 1 else None, "verify_indexes"):
        plans = await _plans(client, models, modify=True)
        _verify_collections(plans)
        problems: list[tuple[IndexEntry, str]] = []
        for plan in plans:
            for index in plan.create:
                if strict or index.unique or index.expire_after is not None:
                    kind = (
                        "unique index" if index.unique else "TTL index" if index.expire_after is not None else "index"
                    )
                    where = f"{index.name} of {plan.collection.full_name}"
                    problems.append(
                        (
                            _entry(plan.collection, index.name, index.keys),
                            f"{index.declared_by}: the {kind} {where} does not exist",
                        )
                    )
            for index, differ in plan.modify:
                if strict or "expireAfterSeconds" in differ:
                    what = " and ".join(
                        {"expireAfterSeconds": "expire_after", "hidden": "hidden"}.get(name, name) for name in differ
                    )
                    problems.append(
                        (
                            _entry(plan.collection, index.name, index.keys),
                            f"{index.declared_by}: the index {index.name} of {plan.collection.full_name} exists with "
                            f"another {what}",
                        )
                    )
        if problems:
            count = len(problems)
            raise MissingIndexError(
                f"{count} declared {'index is' if count == 1 else 'indexes are'} missing: "
                + "; ".join(text for _, text in problems)
                + ". Run `await client.ensure_indexes()` (a deployment step; `modify=True` changes a TTL or hidden "
                "in place) to build them",
                missing=[entry for entry, _ in problems],
            )
        return _report(plans)


def _verify_collections(plans: Sequence[_CollectionPlan]) -> None:
    """Refuses a declared view or time series collection that is missing, or whose options differ.

    Raises:
        CollectionMismatchError: For the first of them, naming every one.
    """
    from bsonic.errors import CollectionMismatchError

    problems: list[tuple[str, tuple[str, ...], str]] = []
    for plan in plans:
        name = plan.collection.full_name
        if plan.create_collection:
            problems.append((name, ("missing",), f"{plan.described} does not exist"))
        elif plan.modify_collection:
            what = " and ".join(plan.modify_collection)
            problems.append((name, plan.modify_collection, f"{plan.described} exists with another {what}"))
    if problems:
        raise CollectionMismatchError(
            "; ".join(text for _, _, text in problems) + ". Run `await client.ensure_indexes()` (a deployment step; "
            "`modify=True` changes them in place) to create them as their models declare",
            collection=problems[0][0],
            options=problems[0][1],
        )


async def ensure_indexes(
    client: Client, models: Sequence[type], *, modify: bool = False, module: str | Sequence[str] | None = None
) -> IndexReport:
    """Creates the indexes that ``models`` declare and their collections lack (it drops nothing).

    Raises:
        IndexConflictError: An index exists with other keys or options than declared (before
            anything is changed), or MongoDB refuses one beside an existing index.
    """
    models = _models_of(models, module)
    with client._model_span(models[0] if len(models) == 1 else None, "ensure_indexes"):
        return await _ensure(client, models, modify=modify)


async def _ensure(client: Client, models: Sequence[type], *, modify: bool) -> IndexReport:
    from bsonic.errors import CommandError, IndexConflictError

    plans = await _plans(client, models, modify=modify)
    _warn(plans, 4)  # _ensure <- ensure_indexes <- Client.ensure_indexes <- the caller
    for plan in plans:
        collection = plan.collection
        if plan.view is not None:
            await _ensure_view(plan, modify=modify)
            continue
        if plan.timeseries is not None:
            await _ensure_timeseries(plan, modify=modify)
        if plan.images:
            await _keep_images(collection, exists=plan.exists)
        if plan.create:
            try:
                await collection.create_indexes([index.to_index() for index in plan.create])
            except CommandError as error:
                if error.code not in (85, 86):  # IndexOptionsConflict, IndexKeySpecsConflict
                    raise
                conflict = IndexConflictError(
                    f"{collection.full_name}: MongoDB refused an index beside one that exists: {error.message}",
                    collection=collection.full_name,
                )
                conflict.code, conflict.code_name, conflict.labels = error.code, error.code_name, error.labels
                raise conflict from error
        for index, differ in plan.modify:
            change: dict[str, Any] = {"name": index.name}
            if "expireAfterSeconds" in differ:
                change["expireAfterSeconds"] = index.expire_after
            if "hidden" in differ:
                change["hidden"] = index.hidden
            await collection.database.command({"collMod": collection.name, "index": change})
    return _report(plans)


async def _ensure_view(plan: _CollectionPlan, *, modify: bool) -> None:
    """Creates the view of ``plan`` (``create``), or changes its source and pipeline in place (``collMod``).

    A view that another caller created meanwhile is compared again, as ``modify`` says: without
    it, one that differs is refused (``CollectionMismatchError``) rather than changed.
    """
    from bsonic.errors import CommandError

    collection, view = plan.collection, plan.view
    assert view is not None
    if plan.create_collection:
        try:
            await collection.database.command({"create": collection.name, **view})
        except CommandError as error:
            if error.code != 48:  # NamespaceExists: created meanwhile, compared again
                raise
            plan.create_collection = False
            _plan_view(plan, await _collection_info(collection), modify=modify)
            if not plan.modify_collection:
                return
        else:
            return
    if plan.modify_collection:
        await collection.database.command({"collMod": collection.name, **view})


async def _ensure_timeseries(plan: _CollectionPlan, *, modify: bool) -> None:
    """Creates the time series collection of ``plan``, or changes its options in place (``collMod``)."""
    from bsonic.errors import CommandError

    collection, declared = plan.collection, plan.timeseries
    assert declared is not None
    if plan.create_collection:
        try:
            await collection.database.command({"create": collection.name, **declared})
        except CommandError as error:
            if error.code != 48:  # NamespaceExists: created meanwhile, compared again
                raise
            plan.create_collection = False
            _plan_timeseries(plan, await _collection_info(collection), modify=modify)
        else:
            return
    if plan.change:
        # One command each: MongoDB 8.0 and later refuse them together (72).
        for option, value in plan.change.items():
            await collection.database.command({"collMod": collection.name, option: value})


async def _keep_images(collection: Collection, *, exists: bool) -> None:
    """Makes the collection keep pre- and post-images: creates it so, or changes it (``collMod``)."""
    from bsonic.errors import CommandError

    option = {_IMAGES: {"enabled": True}}
    if not exists:
        try:
            await collection.database.command({"create": collection.name, **option})
        except CommandError as error:
            if error.code != 48:  # NamespaceExists: created meanwhile, changed below
                raise
        else:
            return
    await collection.database.command({"collMod": collection.name, **option})
