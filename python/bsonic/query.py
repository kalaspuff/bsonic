"""Queries: the documents of a model that a filter finds, read as instances (docs/design/api.md 5.3 and 5.4).

``client.model(User).find(User.age >= 18)``, or ``User.find(client, User.age >= 18)``, returns a
:class:`Query`. Queries are immutable: every builder method returns a new one, and nothing is read
until the query is iterated or one of its reads is awaited. Iteration reads the server's batches
and keeps the next one in flight while the application works through the current one.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal, Self, cast, overload, override

from bsonic import _core, _joins
from bsonic._delete_rules import MAX_CASCADE, check_max_cascade
from bsonic._schema import epoch_millis, is_pydantic, schema_of, subclasses
from bsonic._utils import count, seconds, slot_copier, with_article
from bsonic.concerns import read_preference_argument
from bsonic.errors import (
    BsonicError,
    CommandError,
    DocumentDecodeError,
    DocumentNotFoundError,
    FieldError,
    InvalidCursorError,
    InvalidDocumentError,
)
from bsonic.expressions import (
    _ABSOLUTE,
    _ARRAYS,
    Condition,
    Path,
    SortKey,
    TextScore,
    _compile,
    _Context,
    _plain,
    _secret_inside,
    _secret_on,
    _shared,
    _type_at,
    _unwrap,
    and_,
    compile_searched,
    compile_sort,
    searches,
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
from bsonic.models import _PARTIAL, _READ_ONLY, Document, _Persistence

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Iterator, Sequence
    from datetime import timedelta
    from types import TracebackType

    from bsonic._core import RawBatch, RawDocument, Ref, ValueKind
    from bsonic._schema import TypeSpec
    from bsonic.aggregation import _RefPath
    from bsonic.concerns import ReadPreference, ReadPreferenceMode
    from bsonic.cursor import RawBatchCursor
    from bsonic.expressions import UpdateAction
    from bsonic.repository import Repository
    from bsonic.results import ExecutionPlan, ExplainVerbosity, QueryPlan, UpdateResult

__all__ = ["DecodeErrorPolicy", "Page", "ProjectedQuery", "Query", "QueryCursor"]

#: What a read of several documents does with one that does not fit its model: ``"raise"``
#: :class:`~bsonic.errors.DocumentDecodeError`, ``"skip"`` it (and emit ``document.skipped``), or
#: call a function with the error, which returns an instance in its place or ``None`` to skip it.
type DecodeErrorPolicy = Literal["raise", "skip"] | Callable[[DocumentDecodeError], Any]

#: Documents per page when a query sets no page size.
DEFAULT_PAGE_SIZE: Final = 100

# A page cursor holds sort values; one longer than this is no cursor bsonic wrote for a sane page.
_MAX_CURSOR: Final = 65_536
#: The codes of a server's refusal of a result over the 16 MiB of a document: BSONObjectTooLarge,
#: and the $lookup stage's own (older servers).
_TOO_LARGE: Final = frozenset({10334, 4568})

# What raw() reads into: the documents as RawDocuments, not decoded.
_RAW: Final[Any] = object()

#: What MongoDB does with a search of a view, by whether it is a text search (else ``near()``).
_VIEW_SEARCHES: Final = {
    True: VIEW_TEXT_SEARCH,
    False: "refuses near() on a view (5626500), whose documents it cannot sort by distance",
}

#: Why a query with near() takes no join(): the join's read is an aggregate.
_NEAR_JOINED: Final = (
    "join() reads through an aggregation, where MongoDB refuses near(): on a field of points, use "
    "within_distance() (and sort by distance in Python); on lines and polygons, an aggregation that starts with "
    "a $geoNear stage (aggregate().stage(bsonic.raw_pipeline([{'$geoNear': ...}])).lookup(...))"
)

# BSON types that MongoDB sorts as one (numbers compare by value, whatever their type).
_SORTS_AS: Final = {"int": "number", "long": "number", "double": "number", "decimal": "number"}


@dataclass(frozen=True, slots=True)
class Page[M]:
    """One page of a query (:meth:`Query.page`).

    Attributes:
        items: The instances of the page, in the query's order.
        cursor: Opaque text that continues after this page (``query.after(cursor).page()``), or
            ``None`` on the last page. It shows the sort values of the page's last document, so it
            is safe to hand to API clients only for fields they may see; it can move the page,
            never change the filter.
    """

    items: list[M]
    cursor: str | None

    def __iter__(self) -> Iterator[M]:
        return iter(self.items)

    def __len__(self) -> int:
        return len(self.items)

    @property
    def has_more(self) -> bool:
        """Whether documents follow this page: ``cursor`` is not ``None`` (as dynamoxy's ``Page.has_more``).

        Under ``limit()`` it says what ``cursor`` says: on the page the limit cut, it is ``True``
        when documents follow beyond the limit, though ``pages()`` yields no page after it.
        """
        return self.cursor is not None


class Query[M: _Persistence]:
    """The documents of a model that a filter finds, in an order; immutable, read on demand.

    Build it with the repository's :meth:`~bsonic.Repository.find` (or ``Model.find(client,
    ...)``), refine it with the builder methods, each of which returns a new query, and read it:

    Example::

        adults = users.find(User.age >= 18).sort(User.name).limit(50)
        async for user in adults:  # batch by batch, the next one read ahead
            ...
        first = await adults.first()
        everyone = await adults.all()
        total = await users.find(User.age >= 18).count()
        cities = await users.find(User.active == True).distinct(User.city)  # list[str]
        ids = await users.find(User.age >= 18).ids(User.id)  # the ids, typed by the id's path (ids(): list[Any])
        cards = await users.find().only(User.name, User.email).all()  # partial instances
        summaries = await users.find().project(UserCard).all()  # list[UserCard]
        page = await users.find().sort(User.created_at.desc()).page_size(20).page()
        next_page = await users.find().sort(User.created_at.desc()).page_size(20).after(page.cursor).page()
    """

    __slots__ = (
        "_after",
        "_allow_disk_use",
        "_batch_size",
        "_collation",
        "_comment",
        "_conditions",
        "_fetch",
        "_fields",
        "_given",
        "_hint",
        "_into",
        "_joins",
        "_limit",
        "_lookup",
        "_max_time",
        "_on_decode_error",
        "_page_size",
        "_prefetch",
        "_read_only",
        "_read_preference",
        "_repository",
        "_skip",
        "_sort",
        "_through",
    )

    def __init__(self, repository: Repository[M]) -> None:
        self._repository = repository
        self._conditions: tuple[dict[str, Any], ...] = ()
        #: The conditions as given, for the repr.
        self._given: tuple[Condition, ...] = ()
        self._sort: tuple[SortKey | TextScore, ...] = ()
        self._limit: int | None = None
        self._skip: int | None = None
        self._batch_size: int | None = None
        self._prefetch = 1
        self._hint: str | dict[str, Any] | None = None
        self._collation: dict[str, Any] | None = None
        self._allow_disk_use: bool | None = None
        self._read_preference: ReadPreference | None = None
        self._comment: str | None = None
        self._max_time: float | None = None
        self._on_decode_error: DecodeErrorPolicy | None = None
        self._page_size: int | None = None
        self._after: tuple[str, list[Any]] | None = None
        #: only() (True) or exclude() (False), and the stored keys it names.
        self._fields: tuple[bool, frozenset[str]] | None = None
        self._read_only = False
        #: What the documents are read as, when not the model: a class (project()) or _RAW (raw()).
        self._into: Any = None
        #: The paths of references fetch() loads, and the joins of join().
        self._fetch: tuple[_joins.Reference, ...] = ()
        #: The paths of fetch()'s through=, loaded level by level from what the paths of _fetch load.
        self._through: tuple[_joins.Reference, ...] = ()
        self._joins: tuple[_joins.Join, ...] = ()
        #: Whether the reads send one aggregate (join(), or first() and one() of fetch()).
        self._lookup = False

    def _replace(self, **changes: Any) -> Self:
        query = cast("Self", _copy_query(self))  # (a copy of its own class)
        for name, value in changes.items():
            object.__setattr__(query, name, value)
        return query

    @override
    def __repr__(self) -> str:
        model = self._repository.model_class
        try:
            # Compiled again from the conditions, with the values of secret fields hidden.
            context = _Context(model, lenient=True)
            shown = repr(_plain(self._filter([_compile(condition, context) for condition in self._given])))
            for join in self._joins:
                target = _Context(join.target, lenient=True)
                conditions = [_plain(_compile(condition, target)) for condition in join.conditions]
                shown += f" join({join.reference.path!r}{''.join(f', {item!r}' for item in conditions)})"
            if self._fetch:
                paths = ", ".join(repr(reference.path) for reference in self._fetch)
                if self._through:
                    paths += f", through=({''.join(f'{reference.path!r},' for reference in self._through)})"
                shown += f" fetch({paths})"
        except Exception as error:  # noqa: BLE001 - a repr never raises
            shown = f"<{error}>"
        return f"<bsonic.Query {model.__name__} {shown}>"

    # ---- building ---------------------------------------------------------------------------

    def filter(self, *conditions: Condition | bool) -> Self:
        """The query with more conditions, all of which must hold (``&``).

        Raises:
            TypeError: A condition is not one, or uses a path of another model.
        """
        if not conditions:
            return self
        condition = and_(*conditions)
        compiled, text, near = compile_searched(condition, self._repository.model_class)
        given = (*self._given, condition)
        if self._given:  # (the first filter's searches are the condition's)
            text, near = searches(given)
        if text and self._hint is not None:
            raise TypeError("MongoDB takes no hint() in a query with bsonic.text_search(), which uses the text index")
        if near and self._joins:
            raise TypeError(_NEAR_JOINED)
        if text or near:
            refused = view_refusal(self._repository.model_class, _VIEW_SEARCHES[text])
            if refused is not None:
                raise TypeError(refused)
        return self._replace(_conditions=(*self._conditions, compiled), _given=given)

    def sort(self, *keys: SortKey | Path[Any] | TextScore) -> Self:
        """The query in this order (``User.name``, ``User.age.desc()``), replacing any order given before.

        On a :class:`bsonic.PydanticModel`, type checkers see a class attribute as the field's value
        (``str``): pass ``bsonic.attr(Task.title)`` (or ``bsonic.attr(Task.title).desc()``).
        ``bsonic.text_score()`` orders by the score of the query's ``bsonic.text_search()``, best
        first; such an order takes no pages.

        Raises:
            TypeError: A key is a path of another model, or names elements (``each()``).
            ValueError: A path is given twice.
        """
        normalized = tuple(key if isinstance(key, (SortKey, TextScore)) else SortKey(key, 1) for key in keys)
        model = self._repository.model_class
        try:
            compile_sort(normalized, model)
        except TypeError as error:
            others = [
                key.path
                for key in normalized
                if isinstance(key, SortKey)
                and isinstance(key.path, Path)
                and key.path._root == _ABSOLUTE
                and key.path._model is not None
                and not (issubclass(key.path._model, model) or issubclass(model, key.path._model))
            ]
            # The keys are checked in order, so the first of `others` is the one refused. A path of a
            # sibling model whose field an abstract base of both declares as both store it: the error
            # names the base's path, which this query orders by. Any other path (also a sibling's
            # field that the base lacks, or that one of them declares again differently) gets the
            # advice, which starts with what the query orders by.
            if others and not _shared(others[0], model):
                raise TypeError(
                    f"{error}: a query orders (and pages) by the fields of {model.__name__}; to order by the fields "
                    "of the documents its references point to, sort in Python after fetch() or join(), or use an "
                    "aggregation (aggregate().lookup(...).unwind(...).sort(...))"
                ) from None
            raise
        return self._replace(_sort=normalized)

    def limit(self, limit: int | None) -> Self:
        """At most ``limit`` documents (``None``: no limit).

        ``limit(0)`` is no documents, as the slice ``[:0]`` is: :meth:`all` returns ``[]``,
        :meth:`first` ``None`` and :meth:`count` 0, and nothing is sent (MongoDB reads a limit of
        0 as no limit, so bsonic never sends one).
        """
        return self._replace(_limit=None if limit is None else count(limit, "limit", minimum=0))

    def skip(self, skip: int | None) -> Self:
        """Skips the first ``skip`` documents; the server walks them all, so keep it small (see :meth:`page`)."""
        return self._replace(_skip=None if skip is None else count(skip, "skip", minimum=0))

    def batch_size(self, size: int | None) -> Self:
        """Documents per batch from the server (default: the server's, 101 in the first and up to 16 MiB)."""
        return self._replace(_batch_size=None if size is None else count(size, "batch_size", minimum=1))

    def prefetch(self, batches: int = 1) -> Self:
        """Batches to read ahead while iterating (default 1; ``0`` reads each when it is needed).

        Queries of a session's repository read no batch ahead: a session runs one operation at a
        time.
        """
        return self._replace(_prefetch=count(batches, "prefetch", minimum=0))

    def hint(self, index: Index | str | dict[str, Any]) -> Self:
        """The index to use: one declared on the model (``hint(Place.by_kind_rating)``), its name or its keys.

        A view's model takes the indexes of its source (``ActiveProduct.find().hint(Product.by_name)``).

        Raises:
            TypeError: An :class:`~bsonic.Index` that the model's collection does not declare.
        """
        if searches(self._given)[0]:
            raise TypeError("MongoDB takes no hint() in a query with bsonic.text_search(), which uses the text index")
        if isinstance(index, Index):
            declared = declared_index(self._repository.model_class, index)
            if declared is None:
                raise TypeError(undeclared_hint(self._repository.model_class))
            return self._replace(_hint=declared.name)
        if not isinstance(index, (str, dict)):
            got = type(index).__name__
            raise TypeError(f"hint() takes an index declared on the model, its name or its keys, got {got}")
        return self._replace(_hint=index)

    def comment(self, comment: str) -> Self:
        """A comment shown with the query in the server's logs and profiler."""
        if not isinstance(comment, str):
            raise TypeError(f"comment() takes a str, got {type(comment).__name__}")
        return self._replace(_comment=comment)

    def collation(self, collation: Mapping[str, Any]) -> Self:
        """Language-aware string comparison for the filter and the sort (as ``Index(..., collation=...)`` declares it).

        Example::

            class User(bsonic.Model, collection="users"):
                name: Attr[str]

                by_name_folded = bsonic.Index("name", collation={"locale": "en", "strength": 2})


            folded = {"locale": "en", "strength": 2}  # case-insensitive
            ada = await User.find(client, User.name == "ADA").collation(folded).first()

        A query uses an index whose collation is the query's: ``hint()`` it (or let the server choose)
        to read through the index declared above, and ``explain()`` shows whether it did. The
        in-memory MongoDB refuses a collation other than ``{"locale": "simple"}``
        (``UnsupportedFeatureError``). It applies to every read of the query, to the order of
        ``page()``/``pages()``, and to ``update()`` and ``delete()``; a page's cursor is of the
        collation its query had.

        Raises:
            TypeError: ``collation`` is not a mapping with a ``locale``.
            ValueError: The query has :meth:`join` conditions on a model whose ids may be text,
                which ``$lookup`` would compare with the collation (a collation other than
                ``{"locale": "simple"}``).
        """
        if not isinstance(collation, Mapping):
            raise TypeError(
                f"collation() takes a mapping ({{'locale': 'en', 'strength': 2}}), got {type(collation).__name__}"
            )
        locale = collation.get("locale")
        if not isinstance(locale, str) or not locale:
            raise TypeError(
                f"collation() needs the locale of the comparison ({{'locale': 'en'}}), got {dict(collation)!r}"
            )
        if dict(collation) != SIMPLE_COLLATION:
            refused = view_refusal(self._repository.model_class, VIEW_COLLATION)
            if refused is not None:
                raise TypeError(refused)
        query = self._replace(_collation=dict(collation))
        _joins.check_collation(query)
        return query

    def allow_disk_use(self, allow: bool = True) -> Self:
        """Lets the server's sort write temporary files when it needs more than its memory limit (``find``).

        It applies to the query's reads of documents (iteration, ``all()``, ``ids()``, pages, and
        ``explain()``); reads that cannot sort more than one document (``first()``, ``exists()``),
        counts and distinct values do not need it, and ``update()`` and ``delete()`` refuse it.

        Raises:
            TypeError: ``allow`` is not a bool.
        """
        if not isinstance(allow, bool):
            raise TypeError(f"allow_disk_use() takes a bool, got {type(allow).__name__}")
        return self._replace(_allow_disk_use=allow)

    def read_preference(self, preference: ReadPreference | ReadPreferenceMode) -> Self:
        """Which members of a replica set serve this query (``repo.with_options(read_preference=...)`` for one query).

        Example::

            report = await Order.find(client, Order.month == month).read_preference("secondaryPreferred").all()

        It applies to every read of the query (``explain()`` runs on the primary, as a command does),
        not in a transaction, which reads from the primary, and ``update()`` and ``delete()`` refuse it.

        Raises:
            TypeError: ``preference`` is not a :class:`~bsonic.ReadPreference` or a mode's name.
            ValueError: An unknown mode.
        """
        return self._replace(_read_preference=read_preference_argument(preference))

    def timeout(self, timeout: float | timedelta) -> Self:
        """The server's time limit for each of the query's requests (seconds or ``timedelta``)."""
        return self._replace(_max_time=seconds(timeout, "timeout"))

    def on_decode_error(self, policy: DecodeErrorPolicy) -> Self:
        """What to do with a document that does not fit the model (default: the model's, else ``"raise"``).

        ``"skip"`` leaves it out and emits ``document.skipped``; a function receives the
        :class:`~bsonic.errors.DocumentDecodeError` and returns an instance in its place, or
        ``None`` to leave it out.
        """
        _check_policy(policy)
        return self._replace(_on_decode_error=policy)

    def page_size(self, size: int) -> Self:
        """Documents per :meth:`page` (default 100)."""
        return self._replace(_page_size=count(size, "page_size", minimum=1))

    def after(self, cursor: str | None) -> Self:
        """The query continued after the page whose :attr:`Page.cursor` this is (``None``: from the start).

        The cursor must come from a page of a query with the same order: call :meth:`sort` first.

        Raises:
            InvalidCursorError: The cursor is not one that a page of this order returned (a
                ``ValueError``). One whose values are too deep for the filter of this query (its
                conditions nest them) is refused by the read that sends it.
            TypeError: The order has a field that pages cannot follow (see :meth:`page`).
        """
        if cursor is None:
            return self._replace(_after=None)
        if not isinstance(cursor, str):
            raise TypeError(f"after() takes the cursor of a page (a str), got {type(cursor).__name__}")
        keys = self._keyset()
        values = _decode_cursor(cursor, _fingerprint(keys, self._collation), len(keys))
        id_path = self._repository._id_path
        try:
            for (_, _, path), value in zip(keys, values, strict=True):
                _check_cursor_value(path if path is not None else id_path, value)
            # The filter the values go in, alone: a value too deep for it is no page's. (The read
            # checks it again under the conditions and the scope it nests in: _filter().)
            _core.encode(_after_filter(keys, values))
        except BsonicError:
            raise InvalidCursorError(_NOT_A_CURSOR) from None
        return self._replace(_after=(_fingerprint(keys, self._collation), values))

    def only(self, *paths: Path[Any]) -> Self:
        """The query reading only these fields, as partial instances (replacing ``only()`` or ``exclude()``).

        Example::

            cards = await User.find(client).only(User.name, User.email).all()

        The id, the version, the shard key and the type attribute are always read, so that
        ``save()`` checks the version and targets one shard. A field that was not read raises
        :class:`~bsonic.FieldNotLoadedError` (an ``AttributeError``) that names it; ``save()``
        writes only the changes to the fields it read, and ``put()``, ``create()`` and ``copy()``
        refuse a partial instance, which would store the document without the others.
        ``refresh()`` reads it whole.

        Raises:
            TypeError: A path is not a top-level field of the model (``User.address.city``: read
                ``User.address``, or read the fields into a smaller class with :meth:`project`),
                or the model is a pydantic model, whose instances are whole.
        """
        keys = self._stored_keys(paths, "only")
        # A union whose member another field chooses (field(chosen_by=...)) and that field are read
        # together: a save() of one alone would store it without the other to agree with.
        siblings: list[str] = []
        for path in paths:
            field = path._field_spec()
            if field is None:
                continue
            pairs = [field.chosen] if field.chosen is not None else []
            pairs.extend(field.chooses)
            for chosen in pairs:
                sibling = chosen.sibling
                siblings.extend((sibling.stored, *sibling.info.read_names))
                # Every union the field chooses: a save() that changes it is checked against each.
                for other in sibling.chooses:
                    if other.union is not None:
                        siblings.extend((other.union.stored, *other.union.info.read_names))
        fields = (True, keys | frozenset(siblings))
        self._check_fields(fields)
        return self._replace(_fields=fields)

    def exclude(self, *paths: Path[Any]) -> Self:
        """The query reading every field but these, as partial instances (replacing ``only()`` or ``exclude()``).

        Example::

            places = await Place.find(client).exclude(Place.description, Place.reviews).all()

        Partial instances behave as those of :meth:`only` do.

        Raises:
            TypeError: As :meth:`only`.
            ValueError: A path is the id, the version, a field of the shard key or the type
                attribute, which partial instances always read.
        """
        keys = self._stored_keys(paths, "exclude")
        for path in paths:
            field = path._field_spec()
            if field is None:
                continue
            model = self._repository.model_class.__name__
            for chosen in field.chooses:
                union = chosen.union
                if union is not None and union.stored not in keys:
                    raise ValueError(
                        f"exclude() cannot leave out {model}.{field.name}, which chooses the member of "
                        f"{model}.{union.name}: leave out {model}.{union.name} too"
                    )
            chosen = field.chosen
            if chosen is not None and chosen.sibling.stored not in keys:
                raise ValueError(
                    f"exclude() cannot leave out {model}.{field.name}, whose member {model}.{chosen.sibling.name} "
                    f"chooses: a save() would store {chosen.sibling.name} without it to agree with; leave out "
                    f"{model}.{chosen.sibling.name} too"
                )
        always = self._always_read()
        kept = [path._python for path in paths if str(path) in always]
        if kept:
            model = self._repository.model_class.__name__
            raise ValueError(
                f"exclude() cannot leave out {', '.join(f'{model}.{name}' for name in kept)}: partial instances always "
                "read the id, the "
                "version, the shard key and the type attribute, so that save() checks the version and targets one "
                "shard"
            )
        self._check_fields((False, keys))
        return self._replace(_fields=(False, keys))

    def read_only(self) -> Self:
        """The query reading instances that keep no copy of their document's bytes, for reads that never save.

        Example::

            async for order in Order.find(client, Order.month == month).read_only():
                total += order.total

        ``save()`` and ``update()`` refuse such an instance, since it keeps nothing to compare it
        with; ``delete()``, ``refresh()`` and writes by id (``client.model(Order).update(order.id,
        ...)``) work, and so does ``put()``, which writes it whole (but refuses it for a model with
        ``immutable=True`` fields, which it checks against the bytes an instance read).
        """
        return self._replace(_read_only=True)

    def project[R](self, cls: type[R], /) -> ProjectedQuery[R]:
        """The query reading only the fields of a smaller class, as its instances (unbound).

        Example::

            class UserCard(bsonic.Document):  # or a pydantic BaseModel
                name: Attr[str]
                email: Attr[str]


            cards = await User.find(client, User.active == True).project(UserCard).all()  # list[UserCard]

        ``cls`` is a :class:`bsonic.Document` or a pydantic ``BaseModel`` whose fields have the
        names the model stores (``field(stored_name="_id")`` for the id). Only those fields are read,
        and each document is decoded into ``cls`` as :meth:`all` decodes into the model (with
        :meth:`on_decode_error`). Call it last: the query it returns reads (``first()``,
        ``one()``, ``all()``, ``page()``, iteration), and builds no further.

        Raises:
            TypeError: ``cls`` is not such a class (a model's instances are read with
                :meth:`only`), a required field of ``cls`` is not stored by the model, or a
                ``datetime`` field of ``cls`` reads a field that the model stores as epoch
                milliseconds (give it the same ``bsonic.EpochMillisCodec()``).
            ValueError: The query has an ``only()`` or an ``exclude()``: ``cls`` chooses the fields.
        """
        if self._fields is not None:
            raise ValueError("project() reads the fields of its class: remove only() and exclude()")
        self._check_projected("project")
        return ProjectedQuery(self._replace(_into=_projected_class(cls, self._repository.model_class)))

    def raw(self) -> ProjectedQuery[RawDocument]:
        """The query reading :class:`~bsonic.RawDocument` s: read-only mappings of the BSON, decoded on access.

        Example::

            async for document in User.find(client).only(User.name).raw():
                await export.write(bytes(document))

        Nothing is decoded until a value is read (``document["name"]``), so it suits exports
        and proxies that pass documents through. ``only()`` and ``exclude()`` apply; the documents
        are as stored (stored names, undeclared keys), and :meth:`on_decode_error` does not apply.
        """
        self._check_projected("raw")
        return ProjectedQuery(self._replace(_into=_RAW))

    def _check_projected(self, method: str) -> None:
        """Refuses ``project()`` or ``raw()`` of a query that loads references, which their documents do not hold."""
        if self._fetch or any(not join.conditions for join in self._joins):
            raise ValueError(
                f"{method}() reads documents that are not instances of the model, whose references fetch() and join() "
                "cannot load: remove fetch() (and join() without conditions), or read the instances"
            )

    @overload
    def fetch[A, B](
        self,
        *paths: _RefPath | Path[Ref[A] | Ref[B] | None] | Path[list[Ref[A] | Ref[B]] | None],
        through: Sequence[_RefPath] = (),
    ) -> Self: ...
    @overload
    def fetch[A, B, C](
        self,
        *paths: _RefPath | Path[Ref[A] | Ref[B] | Ref[C] | None] | Path[list[Ref[A] | Ref[B] | Ref[C]] | None],
        through: Sequence[_RefPath] = (),
    ) -> Self: ...
    @overload
    def fetch[R: Ref[Any]](
        self,
        *paths: _RefPath
        | Path[R | None]
        | Path[list[R] | None]
        | Path[tuple[R, ...] | None]
        | Path[set[R] | None]
        | Path[frozenset[R] | None],
        through: Sequence[_RefPath] = (),
    ) -> Self: ...
    def fetch(self, *paths: _RefPath | Path[Any], through: Sequence[_RefPath] = ()) -> Self:
        """The query loading the references at these paths with each read: ``ref.value`` is then the document.

        Example::

            houses = await House.find(client, House.city == "Oslo").fetch(House.owner, House.tags).all()
            for house in houses:
                owner = house.owner.value  # Owner | None (None: the owner was deleted), no I/O
                tags = [tag.value for tag in house.tags]

        A path is a field of references of the model (one, optional, or lists, tuples and sets of
        them), or one inside embedded documents and lists of them (``House.address.landlord``,
        ``Post.comments.author``). After each batch of documents the query reads the references
        it holds with one ``batch_get()`` per model they point to, as :func:`bsonic.fetch_refs`
        does (through the query's session or client, with its read preference), and
        :meth:`first` and :meth:`one` read the document and its references with one ``aggregate``
        (a ``$lookup`` of each path), or, in a transaction or when the server refuses that result as
        larger than 16 MiB, the document and then its references as :meth:`all` does. A
        reference whose document does not exist has the value ``None``; a polymorphic target is
        read as the subclass its document is. Instances that point to the same document share its
        instance. Order, pages, cursors, projections and every other setting apply as without
        ``fetch()``; counts, ids and distinct values ignore it.

        ``through`` goes on through the documents loaded: paths of references of the models the
        paths refer to, read level by level with one ``batch_get()`` per model and level, after
        the paths' own read (never with a ``$lookup``)::

            orders = await Order.find(client).fetch(Order.customer, through=(Customer.region, Region.country)).all()
            customer = orders[0].customer.value  # Customer | None
            region = customer.region.value if customer else None  # Region | None, no I/O

        A path of ``through`` is read in every document of its model that a level loads (of any
        path); a model that none loads, and paths that lead back to their own model
        (``Region.parent``, which would read level after level), are refused.

        Two fields of references to one of several models (``Ref[Post] | Ref[Photo]``) that name
        different models go in calls of their own for pyright, which solves the models once per
        call: ``.fetch(Note.about).fetch(Note.filed)``.

        Raises:
            TypeError: A path is not a field of references of the model, or names elements
                (``House.tags[0]``); or :meth:`only` or :meth:`exclude` leaves out its field; or a
                path of ``through`` is of a model that no level loads, or leads back to its model.
            ValueError: The query reads another class (:meth:`project`, :meth:`raw`).
        """
        model = self._repository.model_class
        if not paths:
            raise TypeError(f"fetch() takes the fields of references to load ({model.__name__}.owner, ...)")
        if self._into is not None:
            raise ValueError("fetch() loads the references of the model's instances: call it before project() or raw()")
        fetched = list(self._fetch)
        for path in paths:
            found = _joins.reference(model, path, "fetch")
            if not any(known.key == found.key for known in fetched):
                fetched.append(found)
        if not isinstance(through, (tuple, list)):
            _joins.through_paths(fetched, through, "fetch")  # raises: says what through= takes
        # The paths of earlier calls and these together: each may go on from what another loads.
        further = _joins.through_paths(fetched, [*(known.path for known in self._through), *through], "fetch")
        query = self._replace(_fetch=tuple(fetched), _through=further)
        query._check_fields(query._fields)
        return query

    @overload
    def join[A, B](
        self,
        path: _RefPath | Path[Ref[A] | Ref[B] | None] | Path[list[Ref[A] | Ref[B]] | None],
        /,
        *conditions: Condition | bool,
    ) -> Self: ...
    @overload
    def join[A, B, C](
        self,
        path: _RefPath | Path[Ref[A] | Ref[B] | Ref[C] | None] | Path[list[Ref[A] | Ref[B] | Ref[C]] | None],
        /,
        *conditions: Condition | bool,
    ) -> Self: ...
    @overload
    def join[R: Ref[Any]](
        self,
        path: _RefPath
        | Path[R | None]
        | Path[list[R] | None]
        | Path[tuple[R, ...] | None]
        | Path[set[R] | None]
        | Path[frozenset[R] | None],
        /,
        *conditions: Condition | bool,
    ) -> Self: ...
    def join(self, path: _RefPath | Path[Any], /, *conditions: Condition | bool) -> Self:
        """The query of the documents whose references at ``path`` point to a document meeting ``conditions``.

        Example::

            houses = await House.find(client, House.city == "Oslo").join(House.owner, Owner.name == "Ann").all()
            houses[0].owner.value  # the Owner, loaded by the same read
            tagged = House.find(client).join(House.tags, Tag.label == "garden")  # any of the tags

        The query is then one ``aggregate``: its filter, a ``$lookup`` of the documents the
        references point to (as :meth:`bsonic.Aggregation.lookup` adds them), and a ``$match``
        of the conditions on them (with ``$elemMatch``: for a list of references, one document
        meets every condition). The conditions are on the target model (``Owner.name == "Ann"``),
        checked as ``find()``'s are, values never operators. The references at ``path`` are
        loaded by the same read (as :meth:`fetch` loads them, ``None`` for a document that does
        not exist); without conditions, ``join()`` loads them and keeps every document.
        ``join(House.owner, Owner.id.exists())`` keeps those whose owner exists.

        Order, ``skip()``, ``limit()``, pages and cursors follow the model's own fields: they come
        after the conditions, so a page holds ``page_size()`` documents that meet them. Counts,
        ids and ``exists()`` count the documents that meet them; ``distinct()``, ``explain()``,
        ``update()`` and ``delete()`` refuse a join's conditions. Join several paths with one
        call each; their conditions must all hold.

        A path of references to one of several models (``Attr[Ref[Post] | Ref[Photo]]``, alone,
        optional or in lists) is one ``$lookup`` per model, each keeping the documents whose model
        and id a reference names (ids of two models may be equal), so ``comment.target.value`` is
        the ``Post`` or the ``Photo``. Its conditions are on one of the models, which they name by
        its fields (``join(Comment.target, Post.title == "x")``): they keep the documents whose
        references point to a document of that model meeting them.

        Raises:
            TypeError: ``path`` is not a field of references of the model (as :meth:`fetch`), its
                target (or a member of its union) is in another database (``$lookup`` reads the
                query's database), a condition is not on the target model (of a union, the
                conditions name the fields of no member, or of several), or the path is joined already.
            ValueError: The query reads another class (:meth:`project`, :meth:`raw`), or has a
                :meth:`collation` other than ``{"locale": "simple"}`` and the conditions are on a
                model whose ids may be text, which ``$lookup`` would compare with it.
        """
        model = self._repository.model_class
        if searches(self._given)[1]:
            raise TypeError(_NEAR_JOINED)
        found = _joins.reference(model, path, "join")
        if any(known.reference.key == found.key for known in self._joins):
            raise TypeError(
                f"join({found.path!r}) is given twice: give the conditions in one call "
                f"(join({found.path!r}, first, second)), which one document must meet together"
            )
        elsewhere = _joins.outside(self, (found,))
        if elsewhere is not None:
            database = self._repository.collection.database.name
            raise TypeError(
                f"join({found.path!r}): {elsewhere.__name__} is stored in another database than "
                f"{database!r}, and $lookup reads collections of {database!r} only: fetch() its references instead"
            )
        # A union of references (ADR 0056): the conditions are on the member they name.
        target = found.target if len(found.targets) == 1 else _joins.member_of(found, conditions, repr(found.path))
        checked = _joins.check_conditions(target, conditions, repr(found.path)) if target is not None else ()
        if self._into is not None and not checked:
            raise ValueError("join() loads the references of the model's instances: call it before project() or raw()")
        query = self._replace(_joins=(*self._joins, _joins.Join(found, checked, target)), _lookup=True)
        query._check_fields(query._fields)
        _joins.check_collation(query)
        return query

    def _check_fields(self, fields: tuple[bool, frozenset[str]] | None) -> None:
        """Refuses ``only()`` or ``exclude()`` that leaves out the field of a path that the query loads.

        Raises:
            TypeError: A path of :meth:`fetch` (or of :meth:`join` without conditions) is in a field
                the projection leaves out.
        """
        if fields is None:
            return
        include, keys = fields
        loaded = [*self._fetch, *(join.reference for join in self._joins if not join.conditions)]
        for reference in loaded:
            top = reference.key.split(".", 1)[0]
            if (top in keys) != include:
                how = "only() does not read" if include else "exclude() leaves out"
                raise TypeError(
                    f"fetch() and join() load {reference.path!r}, and {how} its field: read the field, or load "
                    "the references without the projection"
                )

    def _stored_keys(self, paths: tuple[Path[Any], ...], method: str) -> frozenset[str]:
        """The stored keys of top-level fields given to ``only()`` or ``exclude()``, checked."""
        model = self._repository.model_class
        name = model.__name__
        if schema_of(model).pydantic is not None:
            raise TypeError(
                f"{method}() of {name}: a pydantic model's instances are whole (pydantic validates every field); read "
                f"the fields into a smaller class with project()"
            )
        if not paths:
            raise TypeError(f"{method}() takes the fields to read or leave out ({name}.field, ...)")
        keys: set[str] = set()
        context = _Context(model)
        for path in paths:
            if not isinstance(path, Path):
                raise TypeError(f"{method}() takes fields of {name} ({name}.field), got {type(path).__name__}")
            typed = path
            if typed._root != _ABSOLUTE or typed._positional():
                raise TypeError(f"{method}() takes fields of {name} ({name}.field), not {typed!r}")
            context.key(typed)  # a path of this model (or of a class of its hierarchy)
            field = typed._field_spec() if len(typed._stored) == 1 else None
            if field is None:
                raise TypeError(
                    f"{method}() takes top-level fields of {name}, not {typed!r}: give the field that holds it, or "
                    "read the fields into a smaller class with project()"
                )
            if field.role == "computed" and method == "only":
                raise TypeError(
                    f"only() of {name}: {name}.{field.name} is a stored property, which a read does not assign (the "
                    "property computes it from the fields it reads): name the fields it reads, or read the stored "
                    "value into a smaller class with project()"
                )
            keys.add(field.stored)
            keys.update(field.info.read_names)
        return frozenset(keys)

    def _always_read(self) -> frozenset[str]:
        """The stored keys that partial instances always have: id, version, shard key and type attribute."""
        repository = self._repository
        model = repository.model_class
        fields = schema_of(model).fields
        specs = [fields[repository._id_name], *(fields[name.split(".", 1)[0]] for name, _, _ in repository._shard_key)]
        version = schema_of(model).auto.get("version")
        if version is not None:
            specs.append(version)
        keys = {key for spec in specs for key in (spec.stored, *spec.info.read_names)}
        from bsonic.aggregation import _entity_key

        entity = _entity_key(model)
        if entity is not None:
            keys.add(entity)
        return frozenset(keys)

    # ---- what is sent -------------------------------------------------------------------------

    def _projection(self, *, keyset: bool = False) -> dict[str, Any] | None:
        """The projection of what the query reads (``None``: whole documents).

        ``keyset``: a page's read, whose cursor takes the sort values from its last document, so
        the sort fields are read too (whole, at the top level).
        """
        into = self._into
        fields = self._fields
        if fields is None and (into is None or into is _RAW):
            return None
        sort_keys = {name.split(".", 1)[0] for name, _, _ in self._keyset()} if keyset else set()
        if fields is None:  # project(): the stored keys of the class
            keys = _class_keys(into)
            projection = dict.fromkeys(sorted(keys | sort_keys), 1)
            if "_id" not in projection:
                projection["_id"] = 0
            return projection
        include, keys = fields
        if include:
            return dict.fromkeys(sorted(keys | self._always_read() | sort_keys), 1)
        return dict.fromkeys(sorted(keys - sort_keys), 0) or None

    def _read(self) -> int:
        """How the instances are read: ``_PARTIAL`` and ``_READ_ONLY`` bits (see ``Repository._load_batch``)."""
        return (_PARTIAL if self._fields is not None else 0) | (_READ_ONLY if self._read_only else 0)

    def _load_batch(self, batch: RawBatch, policy: DecodeErrorPolicy) -> list[Any]:
        """The documents of a batch as what the query reads: instances of the model or of its class, or raw."""
        into = self._into
        if into is None:
            return self._repository._load_batch(batch, policy, self._read(), self._fields)
        if into is _RAW:
            return batch.raw_documents()
        from bsonic.aggregation import _decode_batch

        return _decode_batch(self._repository, into, batch, policy, result=False)

    def _decode(self, batch: RawBatch, policy: DecodeErrorPolicy) -> list[Any]:
        """A batch of the query's cursor as what the query reads (the references of its joins loaded)."""
        if not self._lookup:
            return self._load_batch(batch, policy)
        if self._into is not None:
            documents, _ = batch.split(_joins.DOCUMENT, [])
            return self._load_batch(documents, policy)
        return _joins.decode(self, batch, policy)

    def _fetches(self) -> tuple[_joins.Reference, ...]:
        """The paths whose references are read after each batch: fetch()'s, but those an aggregate reads."""
        if not self._fetch:
            return ()
        if self._lookup:  # one aggregate: the paths its $lookup cannot read as fetch() does
            return _joins.fetched_apart(self)
        return self._fetch

    def _completes(self) -> bool:
        """Whether :meth:`_complete` reads: paths of :meth:`fetch` read after each batch, or levels of ``through``."""
        return bool(self._through) or bool(self._fetches())

    async def _complete(self, instances: list[Any]) -> list[Any]:
        """``instances`` with the references of :meth:`fetch` loaded (one read per model they point to and level)."""
        if not instances:
            return instances
        fetches = self._fetches()
        if fetches:
            await _joins.fetch(self, instances, fetches)
        if self._through:
            first = [ref for reference in self._fetch for ref in reference.refs(instances)]
            await _joins.load_through(first, self._through, lambda model: _joins.target_repository(self, model))
        return instances

    def _one_read(self) -> Self:
        """A read of one or two documents: with ``fetch()``, one aggregate that loads the references too.

        Not in a transaction: a result the server refuses as too large aborts it, so that no read
        could follow (:meth:`_one_documents`); the read there is the document, then its targets.
        """
        fetch = self._fetch
        if (
            fetch
            and not self._lookup
            and not _joins.fetched_apart(self)
            and not self._repository._in_transaction()
            and not searches(self._given)[1]  # $near is refused in an aggregate's $match
        ):
            return self._replace(_lookup=True)
        return self

    async def _one_documents(self, limit: int) -> tuple[Self, list[bytes]]:
        """The first ``limit`` documents of :meth:`_one_read`'s read, and the query that read them.

        The aggregate of ``fetch()`` puts the targets in each result: one whose targets take more
        than the 16 MiB of a document (``BSONObjectTooLarge``) is read again as :meth:`all`
        reads it, the documents first, then their targets.
        """
        query = self._one_read()
        try:
            return query, await query._documents(limit)
        except CommandError as error:
            if query is self or error.code not in _TOO_LARGE:
                raise
        return self, await self._documents(limit)

    def _load_one(self, data: bytes) -> Any:
        """One document as what the query reads (``DocumentDecodeError`` when it does not fit)."""
        if self._lookup:
            return self._decode(_core.RawBatch.from_documents([data]), "raise")[0]
        if self._into is None and not self._read():
            try:
                return self._repository._load(data)
            except DocumentDecodeError as error:
                raise self._repository._located(error) from error.__cause__
        return self._load_batch(_core.RawBatch.from_documents([data]), "raise")[0]

    def _filter(self, conditions: list[dict[str, Any]] | None = None, *, below: int = 0) -> dict[str, Any]:
        """The filter the query sends, ``below`` levels below the root of its command (a find's: 0).

        Raises:
            InvalidCursorError: The values of :meth:`after`'s cursor make it too deep to send there.
        """
        parts = list(self._conditions) if conditions is None else conditions
        if self._after is not None:
            fingerprint, values = self._after
            keys = self._keyset()
            if _fingerprint(keys, self._collation) != fingerprint:
                raise ValueError(
                    "after(): the cursor is of a page in another order; call sort() and collation() before after()"
                )
            parts.append(_after_filter(keys, values))
            document = self._repository._scoped(_joined(parts))
            self._fits(document, below, lambda: self._repository._scoped(_joined(parts[:-1])))
            return document
        return self._repository._scoped(_joined(parts))

    def _fits(self, document: dict[str, Any], below: int, without: Callable[[], dict[str, Any]] | None) -> None:
        """Refuses the cursor of :meth:`after` whose values make ``document`` too deep ``below`` levels down.

        A cursor's value too deep for the filter of this query (its conditions, its scope and where
        the read nests it) is no page's: :class:`InvalidCursorError`, unless the filter without it
        (``without``) cannot be sent either, which raises its own error.
        """
        if self._after is None:
            return
        try:
            _core.encode(_below(document, below))
        except InvalidDocumentError:
            if without is not None:
                _core.encode(_below(without(), below))
            raise InvalidCursorError(_NOT_A_CURSOR) from None

    def _sort_document(self, *, keyset: bool = False) -> dict[str, Any] | None:
        if keyset or self._after is not None:  # the order of pages, which after()'s filter follows
            return {name: direction for name, direction, _ in self._keyset()}
        if not self._sort:
            return None
        if any(isinstance(key, TextScore) for key in self._sort) and not searches(self._given)[0]:
            raise TypeError(
                "sort(bsonic.text_score()) orders by the score of a text search: add "
                "filter(bsonic.text_search(...)) to the query"
            )
        return compile_sort(self._sort, self._repository.model_class)

    def _keyset(self) -> list[tuple[str, int, Path[Any] | None]]:
        """The order of pages: the sort's stored names and directions, ``_id`` last.

        Raises:
            TypeError: A sort field may hold values of several kinds, arrays, or secrets.
        """
        model = self._repository.model_class
        if not self._sort and searches(self._given)[1]:
            raise TypeError(
                "pages follow the order of fields, and near() orders by distance: read the nearest with limit() and "
                "skip(), or give the query a sort() of fields, which replaces near()'s order as MongoDB's does"
            )
        keys: list[tuple[str, int, Path[Any] | None]] = []
        for key in self._sort:
            if isinstance(key, TextScore):
                raise TypeError(
                    "pages follow the order of fields, from a cursor of the last document's values: an order by "
                    "bsonic.text_score() takes limit() and skip() instead"
                )
            path = key.path
            _check_page_path(path, model.__name__)
            (name,) = compile_sort((key,), model)
            keys.append((name, key.direction, path))
        if not any(name == "_id" for name, _, _ in keys):
            keys.append(("_id", keys[-1][1] if keys else 1, None))
        return keys

    def _policy(self) -> DecodeErrorPolicy:
        if self._on_decode_error is not None:
            return self._on_decode_error
        return self._repository._on_decode_error

    def _raw_cursor(
        self,
        *,
        limit: int | None = None,
        batch_size: int | None = None,
        keyset: bool = False,
        projection: dict[str, Any] | None = None,
    ) -> RawBatchCursor:
        if self._lookup:
            return self._aggregate_cursor(
                _joins.pipeline(
                    self,
                    limit=limit if limit is not None else self._limit,
                    keyset=keyset,
                    projection=projection,
                    load=projection is None and self._into is None,
                ),
                batch_size=batch_size if batch_size is not None else self._batch_size,
            )
        return self._repository.collection.find_raw_batches(
            self._filter(),
            projection=projection if projection is not None else self._projection(keyset=keyset),
            sort=self._sort_document(keyset=keyset),
            skip=self._skip,
            limit=limit if limit is not None else self._limit,
            batch_size=batch_size if batch_size is not None else self._batch_size,
            hint=self._hint,
            max_time=self._max_time,
            allow_disk_use=self._allow_disk_use,
            collation=self._collation,
            comment=self._comment,
            read_preference=self._read_preference,
        )

    def _aggregate_cursor(self, pipeline: list[dict[str, Any]], *, batch_size: int | None = None) -> RawBatchCursor:
        """The cursor of a read that :meth:`join` (or :meth:`fetch`'s ``first()``) sends as one aggregate."""
        return self._repository.collection.aggregate_raw_batches(
            pipeline,
            batch_size=batch_size,
            max_time=self._max_time,
            allow_disk_use=self._allow_disk_use,
            hint=self._hint,
            collation=self._collation,
            comment=self._comment,
            read_preference=self._read_preference,
        )

    def _filtering(self) -> bool:
        """Whether a join's conditions decide which documents the query finds."""
        return any(join.conditions for join in self._joins)

    def _refuse_joins(self, method: str) -> None:
        """Refuses a read that cannot follow the conditions of :meth:`join`.

        Raises:
            ValueError: The query has a join with conditions.
        """
        if self._filtering():
            raise ValueError(
                f"{method}() cannot follow the conditions of join(), on the documents the references point to: read "
                "the ids of the documents that meet them with ids(), and find(Model.id.is_in(ids)), or use an "
                "aggregation (aggregate().lookup(...))"
            )

    # ---- reading ----------------------------------------------------------------------------

    def cursor(self) -> QueryCursor[M]:
        """A cursor over the instances, which closes the server cursor when its block ends.

        Example::

            async with users.find(User.active == True).cursor() as cursor:
                async for user in cursor:
                    if is_last(user):
                        break  # the server cursor is closed as the block ends
        """
        return QueryCursor(self)

    def __aiter__(self) -> QueryCursor[M]:
        return QueryCursor(self)

    def _empty(self) -> bool:
        """Whether the query reads no documents (``limit(0)``): its reads send nothing."""
        return self._limit == 0

    async def first(self) -> M | None:
        """The first instance in the query's order, or ``None``: the first that :meth:`all` would return.

        A document that does not fit the model is handled by :meth:`on_decode_error`, as
        :meth:`all` handles it: ``"skip"`` (or a function that returns ``None``) goes on to the
        next document.
        """
        if self._empty():
            return None
        query = self._one_read()
        if query._lookup:
            query, documents = await self._one_documents(1)  # without the lookup if it took too much
            data = documents[0] if documents else None
        else:
            data = await query._repository.collection._find_one_raw(
                query._filter(),
                projection=query._projection(),
                sort=query._sort_document(),
                skip=query._skip,
                hint=query._hint,
                max_time=query._max_time,
                collation=query._collation,
                comment=query._comment,
                read_preference=query._read_preference,
            )
        if data is None:
            return None
        try:
            instance = query._load_one(data)
        except DocumentDecodeError:
            if query._policy() == "raise":
                raise
        else:
            return (await query._complete([instance]))[0]
        # The first document does not fit: read on, as all() would, with the policy deciding.
        async with query._replace(_prefetch=0).cursor() as cursor:
            async for instance in cursor:
                return instance
        return None

    async def _documents(self, limit: int) -> list[bytes]:
        """The first ``limit`` documents the query reads, as BSON."""
        documents: list[bytes] = []
        async with self._raw_cursor(limit=limit, batch_size=limit) as raw:
            async for batch in raw:
                documents.extend(batch.documents())
                if len(documents) >= limit:  # an aggregate's cursor stays open after a full batch
                    break
        return documents[:limit]

    async def one(self) -> M:
        """The only instance the query finds (documents that :meth:`on_decode_error` leaves out do not count).

        Raises:
            DocumentNotFoundError: None matches.
            ValueError: Several match.
        """
        repository = self._repository
        model = repository.model_class
        if self._empty():
            raise DocumentNotFoundError(f"no {model.__name__} matches the query: its limit is 0", model=model)
        with repository.client._model_span(model, "find"):
            query, documents = await self._one_documents(2)
            try:
                found = query._decode(_core.RawBatch.from_documents(documents), "raise") if documents else []
            except DocumentDecodeError:
                if query._policy() == "raise":
                    raise
                # One does not fit: read again without the limit, as all() would, the policy
                # deciding on each document once, until it kept two.
                found = []
                async with query._replace(_limit=None, _prefetch=0).cursor() as cursor:
                    async for instance in cursor:
                        found.append(instance)
                        if len(found) > 1:
                            break
            else:
                if len(found) == 1:
                    await query._complete(found)
        if not found:
            raise DocumentNotFoundError(f"no {model.__name__} matches the query", model=model)
        if len(found) > 1:
            raise ValueError(
                f"one() expects a single {model.__name__} document, and several match the query: narrow the query, "
                "or use first()"
            )
        return found[0]

    async def all(self) -> list[M]:
        """Every instance the query finds, in its order."""
        if self._empty():
            return []
        repository = self._repository
        with repository.client._model_span(repository.model_class, "find"):
            async with self.cursor() as cursor:
                return [instance async for instance in cursor]

    async def count(self) -> int:
        """How many documents match (``countDocuments``: exact; ``skip`` and ``limit`` apply).

        Raises:
            TypeError: The query has a ``near()``, which MongoDB refuses in the aggregation that
                counts: on a field of points, count with ``within_distance()``; on lines and
                polygons, with a ``$geoNear`` stage.
        """
        if searches(self._given)[1]:
            raise TypeError(
                "count() counts through an aggregation, where MongoDB refuses near(): on a field of points, count "
                "the same documents with within_distance(center, max_distance); on lines and polygons, which "
                "within_distance() finds only when they lie inside the distance, count with a $geoNear stage: "
                "aggregate().stage(bsonic.raw_pipeline([{'$geoNear': {..., 'maxDistance': ...}}, {'$count': 'n'}]))"
            )
        if self._empty():
            return 0
        repository = self._repository
        if self._filtering():
            pipeline = _joins.pipeline(self, limit=self._limit, projection={"_id": 1}, load=False, sort=False)
            async with self._aggregate_cursor([*pipeline, {"$count": "n"}]) as raw:
                async for batch in raw:
                    for document in batch.raw_documents():
                        return int(document["n"])
            return 0
        return await repository.collection.count_documents(
            self._filter(),
            skip=self._skip,
            limit=self._limit,
            hint=self._hint,
            max_time=self._max_time,
            collation=self._collation,
            comment=self._comment,
            read_preference=self._read_preference,
        )

    # ---- writing ----------------------------------------------------------------------------

    def _check_write(self, method: str) -> None:
        """Refuses a query that an ``updateMany`` or ``deleteMany`` would not follow, or that has no filter.

        Raises:
            ValueError: The query has an order, a limit, a skip, a projection or another setting of
                a read, which a write by filter would ignore; or it has no condition.
        """
        ignored = [
            name
            for name, used in (
                ("sort()", bool(self._sort)),
                ("skip()", self._skip is not None),
                ("limit()", self._limit is not None),
                ("batch_size()", self._batch_size is not None),
                ("prefetch()", self._prefetch != 1),
                ("timeout()", self._max_time is not None),
                ("page_size()", self._page_size is not None),
                ("after()", self._after is not None),
                ("allow_disk_use()", self._allow_disk_use is not None),
                ("read_preference()", self._read_preference is not None),
                ("only() or exclude()", self._fields is not None),
                ("read_only()", self._read_only),
                ("on_decode_error()", self._on_decode_error is not None),
                ("fetch()", bool(self._fetch)),
                ("join()", bool(self._joins)),
            )
            if used
        ]
        if ignored:
            raise ValueError(
                f"Query.{method}() writes every document that meets the filter, and would ignore {', '.join(ignored)}: "
                "remove them (to write some of the documents, read their ids with ids() and write by id)"
            )
        if not self._given:
            what = (
                "update_many(bsonic.raw_filter({}), ...)"
                if method == "update"
                else "delete_many(bsonic.raw_filter({}))"
            )
            raise ValueError(
                f"Query.{method}() of a query without a condition would write every document of "
                f"{self._repository.model_class.__name__}: add a filter, or say so with {what} of the repository"
            )

    def _write_filter(self) -> Condition:
        return and_(*self._given)

    async def update(self, *actions: UpdateAction) -> UpdateResult:
        """Applies update actions to every document the query finds, as :meth:`Repository.update_many` does.

        It runs no instance hooks or model validators. A polymorphic subclass's query writes its
        own entities only; ``hint()``, ``collation()`` and ``comment()`` go with the write.

        Example::

            result = await Post.find(client, Post.author == ada.id).update(Post.archived.set(True))
            result.modified_count

        Returns:
            How many documents matched and how many changed.

        Raises:
            ValueError: The query has a ``sort()``, ``skip()``, ``limit()``, a projection or any
                other setting of a read that an update would ignore (nothing is sent), or no
                condition (use the repository's ``update_many(bsonic.raw_filter({}), ...)``).
        """
        self._check_write("update")
        repository = self._repository
        write = repository._plan_update_many(self._write_filter(), actions, False, "update")
        return await repository._send_update_many(
            write, hint=self._hint, collation=self._collation, comment=self._comment
        )

    async def delete(self, *, rules: bool = True, atomic: bool = True, max_cascade: int | None = MAX_CASCADE) -> int:
        """Deletes every document the query finds, as :meth:`Repository.delete_many` does, and returns how many.

        It runs no instance hooks. A polymorphic subclass's query deletes its own entities only;
        ``hint()``, ``collation()`` and ``comment()`` go with the write. When references to the
        model declare delete rules, it applies them as ``delete_many()`` does: it reads the ids
        it deletes first, in one transaction with the delete (``rules=False`` deletes without
        them, ``atomic=False`` applies them without a transaction, and ``max_cascade`` bounds how
        many documents their cascades delete: 10,000 by default, ``None`` for no bound).

        Example::

            deleted = await Post.find(client, Post.author == ada.id).delete()

        Raises:
            ValueError: The query has a ``sort()``, ``skip()``, ``limit()``, a projection or any
                other setting of a read that a delete would ignore (nothing is sent), or no
                condition (use the repository's ``delete_many(bsonic.raw_filter({}))``).
            ReferencedError: A reference to a document says ``on_delete="deny"``, or the cascades
                would delete more than ``max_cascade`` documents (nothing is deleted).
            UnsupportedTopologyError: Rules apply, and the server is standalone (say ``atomic=False``).
            TypeError: The model's collection is a time series collection, rules apply, and
                ``atomic=False`` or ``rules=False`` is not said: MongoDB deletes many of its
                documents outside transactions only (also in the application's transaction).
        """
        if max_cascade is not MAX_CASCADE:
            check_max_cascade(max_cascade, "delete")
        self._check_write("delete")
        repository = self._repository
        applied = repository._delete_rules(repository.model_class) if rules else ()
        if applied:
            from bsonic._delete_rules import delete_many

            with repository.client._model_span(repository.model_class, "delete"):
                return await delete_many(
                    repository,
                    self._write_filter(),
                    applied,
                    atomic=atomic,
                    method="delete",
                    max_cascade=max_cascade,
                    hint=self._hint,
                    collation=self._collation,
                    comment=self._comment,
                )
        write = repository._plan_delete_many(self._write_filter())
        return await repository._send_delete_many(
            write, hint=self._hint, collation=self._collation, comment=self._comment
        )

    # A field of an array (or set) gives its elements, and null when it is optional.
    @overload
    async def distinct[E](self, path: Path[list[E]], /) -> list[E]: ...
    @overload
    async def distinct[E](self, path: Path[list[E] | None], /) -> list[E | None]: ...
    @overload
    async def distinct[E](self, path: Path[tuple[E, ...]], /) -> list[E]: ...
    @overload
    async def distinct[E](self, path: Path[tuple[E, ...] | None], /) -> list[E | None]: ...
    @overload
    async def distinct[E](self, path: Path[set[E]], /) -> list[E]: ...
    @overload
    async def distinct[E](self, path: Path[set[E] | None], /) -> list[E | None]: ...
    @overload
    async def distinct[E](self, path: Path[frozenset[E]], /) -> list[E]: ...
    @overload
    async def distinct[E](self, path: Path[frozenset[E] | None], /) -> list[E | None]: ...
    @overload
    async def distinct[V](self, path: Path[V], /) -> list[V]: ...
    async def distinct(self, path: Any, /) -> list[Any]:
        """The distinct values of a field among the documents the query matches (MongoDB's ``distinct``).

        Example::

            cities = await User.find(client, User.active == True).distinct(User.address.city)  # list[str]
            tags = await Post.find(client).distinct(Post.tags)  # a list[str] field: its elements

        MongoDB's rules apply: a field that holds an array gives its elements (so the values of a
        ``list[str]`` field are ``str``), a document without the field gives nothing, and a
        stored null is ``None``. Values that MongoDB compares as equal count once, and they come
        in MongoDB's order of comparison. Each value is decoded with the field's type, as reads
        of instances decode it (an ``F()`` path's values as stored).

        The read follows the query's session, read preference, read concern, timeout and comment,
        and its hint on MongoDB 7.1 and later (7.0's ``distinct`` takes none, so it goes without).
        The order of the query does not apply; ``limit(0)`` returns ``[]`` without a request.

        Raises:
            TypeError: The path is not one of the model's, names elements (``each()``), or is a
                union whose member another field chooses (``chosen_by=``), which a value alone cannot tell.
            ValueError: The query has a ``skip()`` or a ``limit()`` other than 0: MongoDB's
                ``distinct`` reads every document that matches.
            DocumentDecodeError: A stored value does not fit the field's type.
        """
        repository = self._repository
        model = repository.model_class
        if not isinstance(path, Path):
            raise TypeError(f"distinct() takes a path of {model.__name__} (User.city), got {type(path).__name__}")
        typed = cast("Path[Any]", path)
        if typed._positional():
            raise TypeError(f"distinct() takes a path to a field, not {typed!r}, which names elements of an update")
        key = _Context(model).key(typed)
        self._refuse_joins("distinct")
        spec = typed._type()
        base = spec.inner if spec is not None and spec.form == "optional" else spec
        if base is not None and base.form == "tagged" and len(base.kind) > 5:
            sibling = base.kind[5]
            raise TypeError(
                f"distinct() of {typed!r}: its member is chosen by {sibling}, a field of the document that holds it, "
                "which distinct values come without: read the documents (only() the two fields), or the distinct "
                f"values of {sibling}"
            )
        if self._empty():
            return []
        if self._skip is not None or self._limit is not None:
            raise ValueError(
                "distinct() reads the values of every document the query matches, so skip() and limit() would not "
                "apply: remove them"
            )
        hint = self._hint
        if hint is not None and await repository.client.server_version() < (7, 1):
            hint = None  # MongoDB 7.0's distinct takes no hint: the plan is the server's
        data = await repository.collection._distinct_raw(
            key,
            self._filter(),
            max_time=self._max_time,
            hint=hint,
            collation=self._collation,
            comment=self._comment,
            read_preference=self._read_preference,
        )
        kind = _distinct_kind(typed._type())
        errors: list[tuple[str, str]] = []
        values = list(_core.decode_fields(data, lambda _: kind, errors).values())
        if errors:
            raise _not_fitting(
                model, str(typed), f"a distinct value of {typed!r} in {model.__name__} documents", errors
            )
        return values

    @overload
    async def ids(self) -> list[Any]: ...
    @overload
    async def ids[I](self, id: Path[I], /) -> list[I]: ...
    async def ids(self, id: Path[Any] | None = None, /) -> list[Any]:
        """The ids of the documents the query finds, in its order (a read of ``_id`` alone).

        Example::

            stale = await Session.find(client, Session.expires_at < now).ids(Session.id)  # list[UUID]
            products = await Product.find(client).ids()  # list[Any]: the same values

        Sort, skip, limit, hint, timeout and comment apply, as to :meth:`all`; the ids are decoded
        with the model's id type. Type checkers know a model's id only by the name ``id``, which
        may be an ordinary field of a model whose id is another one, so ``ids()`` is typed
        ``list[Any]``; given the id's path (``ids(Account.internal_id)``, ``bsonic.attr(...)`` on
        a pydantic model), it is typed by the id's field.

        Args:
            id: The path of the model's id, for the static type; it changes nothing at runtime.

        Raises:
            TypeError: ``id`` is not the path of the model's id.
            DocumentDecodeError: A stored ``_id`` does not fit the model's id type.
        """
        query = self if self._filtering() else self._replace(_lookup=False)
        repository = query._repository
        model = repository.model_class
        if id is not None:
            _check_id_path(model, repository._id_name, id)
        if query._empty():
            return []
        kind = _value_kind_of(repository._id_path._type())
        ids: list[Any] = []
        errors: list[tuple[str, str]] = []
        with repository.client._model_span(model, "ids"):
            async with query._raw_cursor(projection={"_id": 1}) as raw:
                async for read in raw:
                    batch = read.split(_joins.DOCUMENT, [])[0] if query._lookup else read
                    for data in batch.documents():
                        found = _core.decode_fields(data, lambda _: kind, errors)
                        if errors:
                            raise _not_fitting(
                                model,
                                repository._id_name,
                                f"the _id of {with_article(model.__name__)} document",
                                errors,
                            )
                        ids.append(found.get("_id"))
        return ids

    async def exists(self) -> bool:
        """Whether a document matches, after those ``skip()`` passes over (``False`` for ``limit(0)``: no request).

        ``skip()`` applies as it does to :meth:`count`: ``query.skip(n).exists()`` says whether more
        than ``n`` documents match.
        """
        if self._empty():
            return False
        if self._filtering():
            pipeline = _joins.pipeline(self, limit=1, projection={"_id": 1}, load=False, sort=False)
            async with self._aggregate_cursor(pipeline, batch_size=1) as raw:
                async for batch in raw:
                    if len(batch):
                        return True
            return False
        data = await self._repository.collection._find_one_raw(
            self._filter(),
            projection={"_id": 1},
            skip=self._skip,  # a document after the skipped ones, as count() counts them
            hint=self._hint,
            max_time=self._max_time,
            collation=self._collation,
            comment=self._comment,
            read_preference=self._read_preference,
        )
        return data is not None

    @overload
    async def explain(self, verbosity: Literal["queryPlanner"] = "queryPlanner") -> QueryPlan: ...
    @overload
    async def explain(self, verbosity: Literal["executionStats", "allPlansExecution"]) -> ExecutionPlan: ...
    @overload
    async def explain(self, verbosity: ExplainVerbosity) -> QueryPlan: ...
    async def explain(self, verbosity: ExplainVerbosity = "queryPlanner") -> QueryPlan | ExecutionPlan:
        """The server's plan of the query: which index it scans, and with a verbosity, what the plan did.

        Example::

            plan = await User.find(client, User.name == "ADA").collation(folded).hint(User.by_name_folded).explain()
            plan["queryPlanner"]["winningPlan"]  # {"stage": "FETCH", "inputStage": {"stage": "IXSCAN", ...}}
            stats = await users.find(User.age >= 18).explain("executionStats")
            stats["executionStats"]["totalDocsExamined"]

        The explain of everything the query sends: its filter, order, ``skip()``, ``limit()``,
        projection, ``hint()``, ``collation()``, ``allow_disk_use()``, ``timeout()`` and
        ``comment()``. ``"executionStats"`` and ``"allPlansExecution"`` run the query. It is
        MongoDB's ``explain`` command, which runs on the primary whatever ``read_preference()`` says
        and which the in-memory MongoDB refuses (``UnsupportedFeatureError``).

        Args:
            verbosity: ``"queryPlanner"`` (the default: the plan, the query does not run),
                ``"executionStats"`` or ``"allPlansExecution"``.

        Returns:
            The server's reply: a :class:`~bsonic.QueryPlan`, and an :class:`~bsonic.ExecutionPlan`
            (with ``executionStats``) for the verbosities that run the query.

        Raises:
            ValueError: An unknown ``verbosity``, or a query with ``limit(0)``, which reads nothing
                (before any request).
        """
        if self._empty():
            raise ValueError("explain() of a query with limit(0): it reads nothing, so there is no plan to show")
        if self._joins:
            raise ValueError(
                "explain() shows the plan of a find, and a query with join() sends an aggregate: explain the "
                "aggregation (Model.aggregate(client).match(...).lookup(...)) with Database.command()"
            )
        return await self._repository.collection.explain(
            self._filter(below=2),  # {"explain": {"find": ..., "filter": ...}}
            projection=self._projection(),
            sort=self._sort_document(),
            skip=self._skip,
            limit=self._limit,
            hint=self._hint,
            max_time=self._max_time,
            allow_disk_use=self._allow_disk_use,
            collation=self._collation,
            comment=self._comment,
            verbosity=verbosity,
        )

    async def page(self) -> Page[M]:
        """One page of the query, in its order with ``_id`` last, and the cursor of the next.

        Pages follow keyset cursors: the next page starts after the last document of this one
        (:meth:`after`), so documents written meanwhile are neither skipped nor repeated.

        Raises:
            TypeError: A sort field may hold values of several kinds (a union, ``Any``), arrays,
                or is ``secret=True`` (the cursor would show its values), before any request; or
                the class of :meth:`project` forbids undeclared keys and lacks the sort fields
                (and ``_id``), which a page reads for its cursor.
            ValueError: The query has a ``skip()`` or a ``limit()``, which would apply to every page.
        """
        if self._skip is not None or self._limit is not None:
            raise ValueError(
                "page() reads page_size() documents after the cursor of the page before, so skip() and limit() "
                "would apply to every page: remove them (page_size() sets how many documents a page has)"
            )
        keys = self._check_pages()
        size = self._page_size or DEFAULT_PAGE_SIZE
        documents: list[bytes] = []
        async with self._raw_cursor(limit=size + 1, batch_size=size + 1, keyset=True) as raw:
            async for batch in raw:
                documents.extend(batch.documents())
        more = len(documents) > size
        documents = documents[:size]
        items = self._decode(_core.RawBatch.from_documents(documents), self._policy()) if documents else []
        cursor = _encode_cursor(keys, self._stored(documents[-1]), self._collation) if more else None
        return Page(await self._complete(items), cursor)

    def _stored(self, data: bytes) -> bytes:
        """The document of the model in a document the query's cursor read (a joined read wraps it)."""
        return _joins.unwrapped(data) if self._lookup else data

    def _check_pages(self) -> list[tuple[str, int, Path[Any] | None]]:
        """The order of pages, after the checks that :meth:`page` and :meth:`pages` make before any request."""
        if self._into is not None and self._into is not _RAW:
            _check_page_class(self._into, self._projection(keyset=True) or {})
        return self._keyset()

    def pages(self) -> AsyncGenerator[Page[M]]:
        """Every page of the query in order, as :meth:`page` and :meth:`after` return them, from one cursor.

        Example::

            query = users.find(User.active == True).sort(User.created_at.desc()).page_size(50)
            async for page in query.pages():
                await process(page.items)
                await checkpoint(page.cursor)  # None on the last page; resume with query.after(cursor).pages()

        The pages and their cursors are those of the loop ``page()``, ``after(page.cursor).page()``
        until the cursor is ``None``, but they are read from one server cursor, in batches of a page
        (and the next batch read ahead, as iteration does: :meth:`prefetch`; a session's queries
        read none). A query that finds nothing has one empty page. :meth:`limit` is the number of
        documents in all, and cuts the last page; its cursor continues after the page's last
        item, and is ``None`` when no document follows.

        The server cursor is closed when the generator ends. After a ``break`` Python finishes
        the generator in the next iteration of the event loop; wrap it in
        ``contextlib.aclosing(query.pages())`` to close the cursor at once.

        Unlike the cursor of ``async for`` over the query, a read that is cancelled (a timeout
        around ``anext(pages)``) or fails (``CommandError`` with code 43, CursorNotFound, when a page took longer to
        process than the server keeps an idle cursor, 10 minutes by default) ends the generator:
        its next step raises ``StopAsyncIteration``, which is not the end of the result. A job that
        must survive that stores each page's cursor and starts again from the last one with
        ``query.after(cursor).pages()``.

        Raises:
            TypeError: As :meth:`page`, when ``pages()`` is called, before any request.
            ValueError: The query has a ``skip()``, which would apply to every page.
        """
        if self._skip is not None:
            raise ValueError(
                "pages() reads page_size() documents after the cursor of the page before, so skip() would apply "
                "to every page: remove it (limit() is the number of documents in all)"
            )
        keys = self._check_pages()
        return self._pages(keys)

    async def _pages(self, keys: list[tuple[str, int, Path[Any] | None]]) -> AsyncGenerator[Page[M]]:
        limit = self._limit
        if limit == 0:  # no documents, and nothing to send
            return
        size = self._page_size or DEFAULT_PAGE_SIZE
        # One document more than the pages hold (a page's cursor says whether one follows).
        raw = self._raw_cursor(limit=None if limit is None else limit + 1, batch_size=size + 1, keyset=True)
        depth = self._prefetch if self._repository.session is None else 0  # as QueryCursor
        ahead = _ReadAhead(raw, depth) if depth else None
        waiting: deque[bytes] = deque()
        exhausted = False
        remaining = limit
        try:
            while True:
                while len(waiting) <= size and not exhausted:
                    batch = await (ahead.next() if ahead is not None else anext(raw, None))
                    if batch is None:
                        exhausted = True
                    else:
                        waiting.extend(batch.documents())
                count = size if remaining is None else min(size, remaining)
                documents = [waiting.popleft() for _ in range(min(count, len(waiting)))]
                more = bool(waiting)  # a document follows (beyond the limit too)
                items = self._decode(_core.RawBatch.from_documents(documents), self._policy()) if documents else []
                cursor = _encode_cursor(keys, self._stored(documents[-1]), self._collation) if more else None
                yield Page(await self._complete(items), cursor)
                if remaining is not None:
                    remaining -= len(documents)
                if not more or remaining == 0:
                    return
        finally:
            if ahead is not None:
                ahead.cancel()
            await raw.close()


#: A copy of a query with the same values, which ``_replace()`` changes.
_copy_query = slot_copier(Query)


class ProjectedQuery[R]:
    """A query that reads its documents as ``R``: a smaller class (:meth:`Query.project`) or raw (:meth:`Query.raw`).

    It reads as the query it came from does, with its filter, order, skip, limit, hint, collation,
    allow_disk_use, read preference, timeout, comment and decode policy; build the query first,
    since this one builds no further.
    """

    __slots__ = ("_query",)

    def __init__(self, query: Query[Any]) -> None:
        self._query = query

    @override
    def __repr__(self) -> str:
        into = self._query._into
        shown = "RawDocument" if into is _RAW else into.__name__
        return f"<bsonic.ProjectedQuery {shown} of {self._query!r}>"

    def cursor(self) -> QueryCursor[R]:
        """A cursor over the documents, which closes the server cursor when its block ends."""
        return QueryCursor(self._query)

    def __aiter__(self) -> QueryCursor[R]:
        return QueryCursor(self._query)

    async def first(self) -> R | None:
        """The first document in the query's order, or ``None`` (as :meth:`Query.first`)."""
        return await self._query.first()

    async def one(self) -> R:
        """The only document the query finds (as :meth:`Query.one`).

        Raises:
            DocumentNotFoundError: None matches.
            ValueError: Several match.
        """
        return await self._query.one()

    async def all(self) -> list[R]:
        """Every document the query finds, in its order."""
        return await self._query.all()

    async def page(self) -> Page[R]:
        """One page of the query, and the cursor of the next (as :meth:`Query.page`).

        Raises:
            TypeError: As :meth:`Query.page`.
            ValueError: As :meth:`Query.page`.
        """
        return await self._query.page()

    def pages(self) -> AsyncGenerator[Page[R]]:
        """Every page of the query in order, from one cursor (as :meth:`Query.pages`).

        Raises:
            TypeError: As :meth:`Query.pages`, when ``pages()`` is called.
            ValueError: As :meth:`Query.pages`.
        """
        return self._query.pages()

    @overload
    async def explain(self, verbosity: Literal["queryPlanner"] = "queryPlanner") -> QueryPlan: ...
    @overload
    async def explain(self, verbosity: Literal["executionStats", "allPlansExecution"]) -> ExecutionPlan: ...
    @overload
    async def explain(self, verbosity: ExplainVerbosity) -> QueryPlan: ...
    async def explain(self, verbosity: ExplainVerbosity = "queryPlanner") -> QueryPlan | ExecutionPlan:
        """The server's plan of the query, with its projection (as :meth:`Query.explain`)."""
        return await self._query.explain(verbosity)


class QueryCursor[M]:
    """The instances of a query, read batch by batch with the next batch in flight.

    ``async for`` over a :class:`Query` uses one; ``async with query.cursor()`` closes its server
    cursor when the block ends. A cancelled read (a timeout around it) loses nothing: the cursor
    stays open, and the next read goes on with the batch that was on its way.
    """

    __slots__ = ("_ahead", "_buffer", "_closed", "_pending", "_query", "_raw")

    def __init__(self, query: Query[Any]) -> None:
        self._query = query
        self._raw: RawBatchCursor | None = None
        self._ahead: _ReadAhead | None = None
        self._buffer: deque[M] = deque()
        self._closed = False
        # A batch decoded whose references fetch() is still reading (kept when that read is cancelled).
        self._pending: list[M] | None = None

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> M:
        buffer = self._buffer
        query = self._query
        while not buffer:
            pending = self._pending
            if pending is None:
                batch = await self._next_batch()
                if batch is None:
                    raise StopAsyncIteration
                pending = query._decode(batch, query._policy())
                if not query._completes():
                    buffer.extend(pending)
                    continue
                self._pending = pending
            await query._complete(pending)
            self._pending = None
            buffer.extend(pending)
        return buffer.popleft()

    async def _next_batch(self) -> RawBatch | None:
        if self._closed:
            return None
        if self._query._empty():  # limit(0): no documents, and nothing to send
            self._closed = True
            return None
        raw = self._raw
        if raw is None:
            raw = self._raw = self._query._raw_cursor()
        # A session runs one operation at a time: a batch read ahead would hold it while the
        # caller reads or writes in it, so a session's queries read each batch when it is needed.
        depth = self._query._prefetch if self._query._repository.session is None else 0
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


class _ReadAhead:
    """Reads a cursor's batches ahead of the consumer, up to ``depth`` of them, in a task.

    The task runs only while batches are missing, and ends when ``depth`` of them wait: a consumer
    that stops reading leaves no task behind, and its cursor is freed (and closed on the server)
    with the query's cursor.
    """

    __slots__ = ("_batches", "_depth", "_done", "_error", "_raw", "_ready", "_task")

    def __init__(self, raw: RawBatchCursor, depth: int) -> None:
        self._raw = raw
        self._depth = depth
        self._batches: deque[RawBatch] = deque()
        self._done = False
        self._error: BaseException | None = None
        self._ready = asyncio.Event()  # a batch, the end or an error is there
        self._task: asyncio.Task[None] | None = None
        self._fill()

    def _fill(self) -> None:
        if self._task is None and not self._done and len(self._batches) < self._depth:
            self._task = asyncio.get_running_loop().create_task(self._run(), name="bsonic-read-ahead")

    async def _run(self) -> None:
        try:
            while len(self._batches) < self._depth:
                batch = await anext(self._raw, None)
                if batch is None:
                    self._done = True
                    break
                self._batches.append(batch)
                self._ready.set()
        except asyncio.CancelledError:
            raise
        except BaseException as error:  # noqa: BLE001 - handed to the consumer
            self._error = error
            self._done = True
        finally:
            self._task = None
            self._ready.set()

    async def next(self) -> RawBatch | None:
        while not self._batches:
            if self._done:
                error, self._error = self._error, None
                if error is not None:
                    raise error
                return None
            self._fill()
            self._ready.clear()
            await self._ready.wait()
        batch = self._batches.popleft()
        self._fill()
        return batch

    def cancel(self) -> None:
        self._done = True
        self._batches.clear()
        task, self._task = self._task, None
        if task is not None:
            task.cancel()


def _value_kind_of(spec: TypeSpec | None) -> ValueKind | None:
    """The kind that decodes values of ``spec`` (``None``: any value, decoded as stored)."""
    if spec is None or spec.form == "any":
        return None
    kind = spec.value_kind
    if kind is None:
        kind = spec.value_kind = _core.ValueKind(spec.kind)
    return kind


def _distinct_kind(spec: TypeSpec | None) -> ValueKind | None:
    """The kind of the values ``distinct()`` returns for a field of type ``spec``.

    An array gives its elements (or null, for an optional array stored as null).
    """
    base = _unwrap(spec)
    if base is None or base.form not in _ARRAYS or base.element is None:
        return _value_kind_of(spec)
    element = base.element
    assert spec is not None
    if element.form == "any":
        return None
    if spec.nullable and not element.nullable:
        return _core.ValueKind(("optional", element.kind))
    return _value_kind_of(element)


def _not_fitting(model: type, field: str, what: str, errors: list[tuple[str, str]]) -> DocumentDecodeError:
    """The error of values that a read decoded with their field's type and that do not fit it."""
    problems = [FieldError(field, message) for _, message in errors]
    return DocumentDecodeError(f"{what} does not fit its type: {problems[0].message}", model=model, errors=problems)


def _projected_class(cls: object, model: type) -> type:
    """The class ``project()`` reads into, checked against the model's stored fields.

    Raises:
        TypeError: Not a ``bsonic.Document`` or pydantic ``BaseModel`` class, a model, an abstract
            class, one with a required field that the model does not store, or one with a plain
            ``datetime`` field where the model stores epoch milliseconds.
    """
    if not isinstance(cls, type) or not (issubclass(cls, Document) or is_pydantic(cls)):
        got = cls.__name__ if isinstance(cls, type) else type(cls).__name__
        raise TypeError(f"project() takes a bsonic.Document or pydantic BaseModel class, got {got}")
    if issubclass(cls, _Persistence):
        raise TypeError(
            f"project() takes a smaller bsonic.Document or pydantic BaseModel class, and {cls.__name__} is a model: "
            "read partial instances of a model with only() or exclude()"
        )
    schema = schema_of(cls)
    if schema.abstract:
        raise TypeError(f"project(): {cls.__name__} is abstract; use a class with instances")
    stored = _model_keys(model)
    for spec in schema.fields.values():
        if spec.missing != ("required",) or any(key in stored for key in (spec.stored, *spec.info.read_names)):
            continue
        raise TypeError(
            f"project(): {cls.__name__}.{spec.name} is required, and {model.__name__} stores no {spec.stored!r} field: "
            f'name it as {model.__name__} stores it (field(stored_name=...), "_id" for the id), or give it a default'
        )
    stored_as_millis = _epoch_millis_keys(model)
    for spec in schema.fields.values():
        if spec.type.name in ("datetime", "datetime | None") and spec.stored in stored_as_millis:
            raise TypeError(
                f"project(): {cls.__name__}.{spec.name} is a datetime, and {model.__name__} stores {spec.stored!r} "
                "as epoch milliseconds: give the field the same codec "
                "(field(codec=bsonic.EpochMillisCodec()), or "
                "Annotated[datetime, bsonic.UseCodec(bsonic.EpochMillisCodec())])"
            )
    return cls


def _check_page_class(cls: type, projection: Mapping[str, Any]) -> None:
    """Refuses a page of ``project(cls)`` when ``cls`` forbids the sort keys a page reads besides its own.

    Raises:
        TypeError: ``cls`` is ``undeclared="forbid"`` and does not declare them.
    """
    if getattr(getattr(cls, "__bsonic_options__", None), "undeclared", None) != "forbid":
        return
    added = sorted(key for key, value in projection.items() if value and key not in _class_keys(cls))
    if added:
        raise TypeError(
            f"page() of project({cls.__name__}): a page reads the sort fields and _id for its cursor "
            f'({", ".join(added)}), and {cls.__name__} forbids keys it does not declare (undeclared="forbid"): '
            f'declare them on {cls.__name__} (field(stored_name="_id") for the id), or read the page without '
            "project()"
        )


def _model_keys(model: type) -> set[str]:
    """The stored keys of the fields of a model and of its subclasses."""
    keys: set[str] = set()
    for klass in [model, *subclasses(model)]:
        for spec in schema_of(klass).declared.values():  # project() reads a stored property's value too
            keys.add(spec.stored)
            keys.update(spec.info.read_names)
    return keys


def _epoch_millis_keys(model: type) -> set[str]:
    """The stored keys of the fields of a model (and of its subclasses) that hold epoch milliseconds."""
    return {
        spec.stored
        for klass in [model, *subclasses(model)]
        for spec in schema_of(klass).declared.values()
        if epoch_millis(spec.type)
    }


def _class_keys(cls: type) -> set[str]:
    """The stored keys that ``project()`` reads for ``cls``: its fields' names and ``read_names``."""
    keys: set[str] = set()
    for spec in schema_of(cls).fields.values():
        keys.add(spec.stored)
        keys.update(spec.info.read_names)
    return keys


def _check_policy(policy: object) -> None:
    if policy not in ("raise", "skip") and not callable(policy):
        raise TypeError(f'on_decode_error takes "raise", "skip" or a function of the error, got {policy!r}')


def _check_page_path(path: Path[Any], model: str) -> None:
    """Refuses a sort field whose order no range condition follows (docs/design/api.md 5.4)."""
    if path._root != _ABSOLUTE or path._array or path._positional():
        raise TypeError(
            f"page() and after() sort on fields of {model}, not on {path!r}: a path through an array or an "
            "untyped path has no order a cursor can continue"
        )
    stored = path._stored
    if _secret_on(path) is not None:
        raise TypeError(f"page() cannot sort on {path!r}, a secret field: its cursors would show its values")
    inside = _secret_inside(_type_at(path, stored))
    if inside is not None:
        raise TypeError(
            f"page() cannot sort on {path!r}: its documents hold {inside}, a secret field, whose values its cursors "
            "would show; sort on another field of the documents"
        )
    spec = _unwrap(_type_at(path, stored))
    if spec is None or spec.form == "any" or spec.form in _ARRAYS:
        raise TypeError(
            f"page() and after() cannot sort on {path!r}: MongoDB sorts arrays and values of several types in an "
            "order no range condition follows; sort on a field of one type"
        )
    brackets = {_SORTS_AS.get(name, name) for name in spec.bson if name != "null"}
    if len(brackets) > 1 or "*" in brackets or "array" in brackets:
        raise TypeError(
            f"page() and after() cannot sort on {path!r}: its values may be of several types "
            f"({', '.join(sorted(spec.bson))}), which no range condition orders as MongoDB sorts them"
        )


def _fingerprint(keys: Sequence[tuple[str, int, Path[Any] | None]], collation: Mapping[str, Any] | None = None) -> str:
    """What a cursor's order is (the sort keys and the collation), so that a cursor of another order is refused."""
    text = ",".join(f"{name}:{direction}" for name, direction, _ in keys)
    if collation:
        text += f"|{sorted(collation.items())!r}"
    return hashlib.blake2b(text.encode(), digest_size=6).hexdigest()


def _stored_value(document: dict[str, Any], name: str) -> Any:
    value: Any = document
    for part in name.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def _check_id_path(model: type, id_name: str, path: object) -> None:
    """Refuses a path given to ``ids()`` that is not the model's id."""
    if isinstance(path, Path):
        typed = cast("Path[Any]", path)
        owner = typed._model
        if typed._stored == ("_id",) and owner is not None and (issubclass(model, owner) or issubclass(owner, model)):
            return
    shown = repr(path) if isinstance(path, Path) else type(path).__name__
    raise TypeError(f"ids() takes the path of the id of {model.__name__} ({model.__name__}.{id_name}), got {shown}")


def _encode_cursor(
    keys: Sequence[tuple[str, int, Path[Any] | None]], last: bytes, collation: Mapping[str, Any] | None = None
) -> str:
    """The cursor after the document ``last``: its stored sort values (null for a missing key)."""
    document = _core.decode(last)
    values = [_stored_value(document, name) for name, _, _ in keys]
    data = _core.encode({"f": _fingerprint(keys, collation), "v": values})
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


_NOT_A_CURSOR: Final = (
    "after(): this is not a page cursor bsonic wrote; pass the cursor of a page of this query as it was "
    "returned (a cursor that came in a request is input: answer 400 on InvalidCursorError)"
)


def _decode_cursor(cursor: str, fingerprint: str, size: int) -> list[Any]:
    if len(cursor) > _MAX_CURSOR:
        raise InvalidCursorError(_NOT_A_CURSOR)
    try:
        data = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        payload = _core.decode(data)
    except (binascii.Error, ValueError, TypeError, BsonicError):
        raise InvalidCursorError(_NOT_A_CURSOR) from None
    values = payload.get("v")
    if not isinstance(values, list) or len(values) != size or not isinstance(payload.get("f"), str):
        raise InvalidCursorError(_NOT_A_CURSOR)
    if payload["f"] != fingerprint:
        raise InvalidCursorError(
            "after(): the cursor is of a page in another order; sort the query, and give it the collation, "
            "as that page's was"
        )
    return cast("list[Any]", values)


#: The BSON types of values by their element type byte (``$type``'s names).
_BSON_TYPES: Final = {
    1: "double",
    2: "string",
    3: "object",
    4: "array",
    5: "binData",
    7: "objectId",
    8: "bool",
    9: "date",
    10: "null",
    16: "int",
    18: "long",
    19: "decimal",
}


def _check_cursor_value(path: Path[Any], value: Any) -> None:
    """Refuses a value of a cursor that its sort field cannot hold (a crafted cursor's regex, say)."""
    if value is None:  # null and a missing key, which every field sorts as
        return
    spec = path._type()
    element = bytes(_core.encode({"v": value}))[4]
    kind = _BSON_TYPES.get(element)
    if spec is None or kind is None:
        raise InvalidCursorError(_NOT_A_CURSOR)
    allowed = {_SORTS_AS.get(name, name) for name in spec.bson}
    if _SORTS_AS.get(kind, kind) not in allowed:
        raise InvalidCursorError(_NOT_A_CURSOR)


def _below(document: dict[str, Any], levels: int) -> dict[str, Any]:
    """``document`` as deep in a document as ``levels`` levels below its root."""
    for _ in range(levels):
        document = {"x": document}
    return document


def _joined(parts: list[dict[str, Any]]) -> dict[str, Any]:
    """The filter of all ``parts`` (each a compiled filter)."""
    if not parts:
        return {}
    return parts[0] if len(parts) == 1 else {"$and": parts}


def _after_filter(keys: Sequence[tuple[str, int, Path[Any] | None]], values: Sequence[Any]) -> dict[str, Any]:
    """The documents after the one whose sort values are ``values``, in MongoDB's sort order.

    Null and a missing key sort before every other value. The cursor's values are operands of
    explicit operators only, so a crafted cursor can move the page, never change the filter.
    """
    branches: list[dict[str, Any]] = []
    for position, (name, direction, _) in enumerate(keys):
        value = values[position]
        prefix = {other: {"$eq": values[index]} for index, (other, _, _) in enumerate(keys[:position])}
        if value is None:
            if direction == 1:  # every value comes after null
                branches.append({**prefix, name: {"$ne": None}})
        elif direction == 1:
            branches.append({**prefix, name: {"$gt": value}})
        else:
            branches.append({**prefix, name: {"$lt": value}})
            if name != "_id":  # null comes last in a descending order
                branches.append({**prefix, name: {"$eq": None}})
    return {"$or": branches} if branches else {"_id": {"$exists": False}}
