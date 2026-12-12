"""Models and embedded documents: :class:`Model`, :class:`Document` and the metaclass behind them.

A model's fields live in ``__slots__``: reading ``user.age`` runs no Python code. Each concrete
class gets a metaclass of its own, whose properties answer ``User.age`` with the field's path, and
the class's ``__setattr__`` validates assignments. Instances that bsonic reads are built in Rust,
without ``__init__`` or validation (docs/design/api.md sections 3.1 and 15).
"""

from __future__ import annotations

import contextlib
import copy as _copy
import difflib
import functools
import inspect
import keyword
import linecache
import re
import sys
import types
import typing
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import (
    TYPE_CHECKING,
    Any,
    ClassVar,
    Final,
    Literal,
    Self,
    cast,
    dataclass_transform,
    overload,
    override,
)

from bsonic import _core
from bsonic._delete_rules import MAX_CASCADE, model_created
from bsonic._schema import (
    COPY,
    DEFAULT,
    FACTORY,
    FACTORY_VALUES,
    REQUIRED,
    Declared,
    Invalid,
    Key,
    Schema,
    check_key,
    check_same_id,
    exact_test,
    field_errors,
    is_pydantic,
    raise_invalid,
    resolve_id,
    schema_of,
    stored_values,
)
from bsonic._utils import with_article
from bsonic.attributes import (
    MISSING,
    FieldInfo,
    Stored,
    _refuse_wrapped_stored,
    created_at,
    field,
    id_field,
    ttl,
    updated_at,
    version,
)
from bsonic.client import Client
from bsonic.client import _current as _current_client
from bsonic.errors import DocumentDecodeError, FieldError, FieldNotLoadedError
from bsonic.expressions import Attr, Condition, Path, RawPipeline, UpdateAction, _unwrap
from bsonic.indexes import ShardKey, check_declarations, model_indexes, refuse_writing_stages
from bsonic.session import Session
from bsonic.types import ObjectId

if TYPE_CHECKING:
    from collections.abc import Set as AbstractSet
    from datetime import timedelta
    from decimal import Decimal

    from pydantic import ValidationInfo

    from bsonic.aggregation import Aggregation
    from bsonic.expressions import _Sequence, _Set, _Value
    from bsonic.indexes import TimeSeries
    from bsonic.query import DecodeErrorPolicy, Query
    from bsonic.repository import Repository

#: The ``condition=`` of the persistence methods.
type _Condition = Condition | bool | None

__all__ = [
    "Document",
    "Model",
    "ModelMeta",
    "ModelOptions",
    "after_delete",
    "after_load",
    "after_save",
    "after_update",
    "before_delete",
    "before_save",
    "before_update",
    "undeclared",
    "upgrade",
    "validator",
]

#: The slots bsonic keeps on instances besides the fields: undeclared keys of a stored document
#: (models and documents), and for models the document's bytes as read and the repository.
_DOCUMENT_SLOTS: Final = ("_bsonic_extra",)
_MODEL_SLOTS: Final = ("_bsonic_extra", "_bsonic_raw", "_bsonic_read", "_bsonic_repo", "_bsonic_unresolved")

#: How a query read an instance, in its ``_bsonic_read`` slot: bits of these, or ``None`` for a
#: whole document read for saving (and for instances not read). ``_PARTIAL``: ``only()`` or
#: ``exclude()`` left fields out, whose slots are empty; ``_READ_ONLY``: ``read_only()`` kept no
#: copy of the document's bytes.
_PARTIAL: Final = 1
_READ_ONLY: Final = 2
_AUTOMATIC: Final = frozenset({"created_at", "updated_at", "version"})


@dataclass(frozen=True, slots=True)
class ModelOptions:
    """A model's class keywords, with what it inherits.

    Attributes:
        is_model: A model (``bsonic.Model``) rather than an embedded document.
        abstract: Declares fields for subclasses; no instances.
        collection: The logical collection name.
        database: The logical database name, when not the client's default.
        entity: The name stored in the type attribute for this class's documents.
        type_attribute: The stored name of the entity (``"_type"`` by default).
        undeclared: ``"keep"`` or ``"forbid"`` keys that no field declares.
        on_decode_error: What the reads of queries do with a document that does not fit
            (``None``: ``"raise"``).
        validate_reads: Documents are validated as they are read, as constructing them would.
        change_stream_images: The collection keeps pre- and post-images for change streams
            (``ensure_indexes()`` turns them on).
        repository: The :class:`~bsonic.Repository` subclass that ``client.model()`` and the model's
            classmethods build (``None``: ``Repository``).
        store_none: ``False`` leaves a ``None`` out of the stored document (an optional field's key
            is not written); ``True`` (the default) stores it as a null.
        view_on: The model whose collection the collection is a view of (``None``: no view).
        pipeline: The view's pipeline: a :func:`~bsonic.raw_pipeline`, or a function of the
            source model's aggregation that returns the view's (``None``: every document as stored).
        timeseries: The collection is a time series collection (a :class:`~bsonic.TimeSeries`).
    """

    is_model: bool
    abstract: bool = False
    collection: str | None = None
    database: str | None = None
    entity: str | None = None
    type_attribute: str | None = None
    undeclared: Literal["keep", "forbid"] = "keep"
    on_decode_error: Any = None
    validate_reads: bool = False
    change_stream_images: bool = False
    repository: Any = None
    store_none: bool = True
    view_on: Any = None
    pipeline: Any = None
    timeseries: Any = None


def check_repository_model(cls: type, repository: type) -> None:
    """Refuses a repository of another model than ``cls`` or one of its bases (``Repository[Model]`` names it)."""
    from bsonic.repository import _model_of_class

    model = _model_of_class(repository)
    if model is not None and not issubclass(cls, model):
        raise TypeError(
            f"{cls.__name__}: repository {repository.__name__} is the repository of {model.__name__}, which "
            f"{cls.__name__} does not extend: use a repository of {cls.__name__} (or of a base of it)"
        )


def resolve_options(
    name: str,
    inherited: list[ModelOptions],
    *,
    is_model: bool,
    library: bool = False,
    base: str = "bsonic.Model",
    abstract: bool = False,
    collection: str | None = None,
    database: str | None = None,
    entity: str | None = None,
    type_attribute: str | None = None,
    undeclared: Literal["keep", "forbid"] | None = None,
    on_decode_error: Any = None,
    validate_reads: bool | None = None,
    change_stream_images: bool | None = None,
    repository: Any = None,
    store_none: bool | None = None,
    view_on: Any = None,
    pipeline: Any = None,
    timeseries: Any = None,
) -> ModelOptions:
    """A class's options: its class keywords, checked, with what its bases declare (``inherited``).

    ``base`` is the class that models of its kind derive from (``bsonic.PydanticModel``), for messages.

    Raises:
        TypeError: A keyword out of place, or a value that it does not take.
    """
    where = name
    base_collection = next((options.collection for options in inherited if options.collection), None)
    base_database = next((options.database for options in inherited if options.database), None)
    base_type_attribute = next((options.type_attribute for options in inherited if options.type_attribute), None)
    base_images = any(options.change_stream_images for options in inherited)
    if not is_model and (collection or database or entity or type_attribute):
        raise TypeError(f"{where}: collection=, database=, entity= and type_attribute= are for models")
    if collection is not None:
        _check_name(collection, "collection", where)
        if base_collection is not None:
            raise TypeError(
                f"{where}: a subclass keeps its base's collection ({base_collection!r}): its documents are the "
                "base's, told apart by entity=. For the same fields in another collection (drafts, an archive), "
                f"declare them on an abstract base (class Shared({base}, abstract=True)) and derive each "
                "collection's model from it (bsonic guide modeling#the-same-shape-in-two-collections)"
            )
    if database is not None:
        _check_name(database, "database", where)
        if base_database is not None:
            raise TypeError(f"{where}: a subclass keeps its base's database ({base_database!r})")
    if type_attribute is not None:
        problem = check_key(type_attribute)
        if problem is not None:
            raise TypeError(f"{where}: type_attribute {type_attribute!r} is refused: {problem}")
        if base_collection is not None or base_type_attribute is not None:
            raise TypeError(f"{where}: type_attribute= is declared where the collection is")
    if entity is not None and (not isinstance(entity, str) or not entity):
        raise TypeError(f"{where}: entity must be a non-empty str, got {entity!r}")
    if undeclared is not None and undeclared not in ("keep", "forbid"):
        raise TypeError(f'{where}: undeclared must be "keep" or "forbid", got {undeclared!r}')
    if on_decode_error is not None:
        if not is_model:
            raise TypeError(f"{where}: on_decode_error= is for models")
        if on_decode_error not in ("raise", "skip") and not callable(on_decode_error):
            raise TypeError(
                f'{where}: on_decode_error must be "raise", "skip" or a function of the error, got {on_decode_error!r}'
            )
    if validate_reads is not None:
        if not is_model:
            raise TypeError(f"{where}: validate_reads= is for models")
        if not isinstance(validate_reads, bool):
            raise TypeError(f"{where}: validate_reads must be a bool, got {validate_reads!r}")
    if change_stream_images is not None:
        if not is_model:
            raise TypeError(f"{where}: change_stream_images= is for models")
        if not isinstance(change_stream_images, bool):
            raise TypeError(f"{where}: change_stream_images must be a bool, got {change_stream_images!r}")
        if base_collection is not None or (collection is None and not abstract):
            raise TypeError(f"{where}: change_stream_images= is declared where the collection is")
    if store_none is not None and not isinstance(store_none, bool):
        raise TypeError(f"{where}: store_none must be a bool, got {store_none!r}")
    if repository is not None:
        if not is_model:
            raise TypeError(f"{where}: repository= is for models")
        from bsonic.repository import Repository

        if not isinstance(repository, type) or not issubclass(repository, Repository):
            raise TypeError(
                f"{where}: repository must be a subclass of bsonic.Repository (class {where}(..., "
                f"repository=MyRepository), with class MyRepository(bsonic.Repository[...])), got {repository!r}"
            )
    base_view = next((options for options in inherited if options.view_on is not None), None)
    if view_on is not None or pipeline is not None:
        if is_model and base_collection is not None:
            raise TypeError(f"{where}: view_on= and pipeline= are declared where the collection is")
        _check_view(where, view_on, pipeline, is_model=is_model, collection=collection, abstract=abstract)
        if change_stream_images:
            raise TypeError(
                f"{where}: a view has no change streams (MongoDB refuses them on views, 166), so no "
                "change_stream_images=; watch the collection of its source"
            )
        source = type.__getattribute__(view_on, "__bsonic_options__")
        if (database or base_database) != source.database:
            hint = f"declare database={source.database!r}" if source.database is not None else "leave out database="
            where_stored = "the client's default database" if source.database is None else repr(source.database)
            raise TypeError(
                f"{where}: a view reads a collection of its own database, and {view_on.__name__} is stored in "
                f"{where_stored}: {hint}"
            )
    base_timeseries = next((options.timeseries for options in inherited if options.timeseries is not None), None)
    if timeseries is not None:
        _check_timeseries(
            where,
            timeseries,
            is_model=is_model,
            declares=collection is not None and base_collection is None,
            abstract=abstract,
            view=view_on is not None or base_view is not None,
            images=bool(change_stream_images) or base_images,
        )
    elif base_timeseries is not None and change_stream_images:
        raise TypeError(_NO_TIMESERIES_STREAMS.format(where=where))
    options = ModelOptions(
        is_model=is_model,
        abstract=abstract,
        collection=collection or base_collection,
        database=database or base_database,
        entity=entity,
        type_attribute=type_attribute or base_type_attribute,
        undeclared=undeclared or next((options.undeclared for options in inherited), "keep"),
        on_decode_error=on_decode_error
        if on_decode_error is not None
        else next((options.on_decode_error for options in inherited if options.on_decode_error), None),
        validate_reads=validate_reads
        if validate_reads is not None
        else any(options.validate_reads for options in inherited),
        change_stream_images=bool(change_stream_images) or base_images,
        repository=repository
        if repository is not None
        else next((options.repository for options in inherited if options.repository is not None), None),
        store_none=store_none if store_none is not None else all(options.store_none for options in inherited),
        view_on=view_on if view_on is not None else base_view.view_on if base_view is not None else None,
        pipeline=pipeline if view_on is not None else base_view.pipeline if base_view is not None else None,
        timeseries=timeseries if timeseries is not None else base_timeseries,
    )
    if is_model and not abstract and not library and options.collection is None:
        raise TypeError(f'{where}: a model needs a collection (class {name}(bsonic.Model, collection="..."))')
    return options


_NO_TIMESERIES_STREAMS: Final = (
    "{where}: MongoDB has no change streams of time series collections (166 on 7.0 and 8.0, 115 on 9.0), so no "
    "change_stream_images="
)


def _check_timeseries(
    where: str, timeseries: Any, *, is_model: bool, declares: bool, abstract: bool, view: bool, images: bool
) -> None:
    """Refuses ``timeseries=`` out of place, or what it does not take."""
    from bsonic.indexes import TimeSeries

    if not is_model:
        raise TypeError(f"{where}: timeseries= is for models")
    if not isinstance(timeseries, TimeSeries):
        raise TypeError(
            f'{where}: timeseries takes a bsonic.TimeSeries (timeseries=bsonic.TimeSeries("taken_at", '
            f'meta_field="sensor")), got {timeseries!r}'
        )
    if not declares and not abstract:
        raise TypeError(
            f"{where}: timeseries= is declared where the collection is "
            f'(class {where}(bsonic.Model, collection="...", timeseries=...))'
        )
    if view:
        raise TypeError(
            f"{where}: a collection is a view (view_on=) or a time series collection (timeseries=), not both"
        )
    if images:
        raise TypeError(_NO_TIMESERIES_STREAMS.format(where=where))


def _check_view(
    where: str, view_on: Any, pipeline: Any, *, is_model: bool, collection: str | None, abstract: bool
) -> None:
    """Refuses ``view_on=`` and ``pipeline=`` out of place, or what they do not take."""
    declares = collection is not None
    if not is_model:
        raise TypeError(f"{where}: view_on= and pipeline= are for models")
    if view_on is None:
        raise TypeError(
            f"{where}: pipeline= is the pipeline of a view, and a view names its source: "
            f'class {where}(bsonic.Model, collection="...", view_on=Source, pipeline=...)'
        )
    if abstract or not declares:
        raise TypeError(
            f"{where}: view_on= is declared on the model of the view, with its name "
            f'(class {where}(bsonic.Model, collection="...", view_on=...))'
        )
    options = getattr(view_on, "__dict__", {}).get("__bsonic_options__") if isinstance(view_on, type) else None
    if options is None or not options.is_model or options.collection is None:
        raise TypeError(
            f"{where}: view_on takes the model whose documents the view reads (a model class that declares or "
            f"inherits a collection), got {view_on!r}"
        )
    if pipeline is not None and not isinstance(pipeline, RawPipeline) and not callable(pipeline):
        raise TypeError(
            f"{where}: pipeline takes a function of the source's aggregation that returns the view's "
            "(pipeline=lambda products: products.match(...)) or a bsonic.raw_pipeline([...]), got "
            f"{type(pipeline).__name__}"
        )
    source: type | None = view_on
    while source is not None:
        # The view would read itself: MongoDB refuses it (48 where the collection exists, 5 a view cycle).
        source_options = type.__getattribute__(source, "__bsonic_options__")
        if source_options.collection == collection:
            through = "" if source is view_on else f", which {view_on.__name__} reads"
            raise TypeError(
                f"{where}: collection={collection!r} is the collection of {source.__name__}{through}, and a view "
                "reads its source: MongoDB refuses a view of that name (a collection exists there, or the view "
                "would read itself); give the view a name of its own (collection=...)"
            )
        source = source_options.view_on
    if isinstance(pipeline, RawPipeline):
        refuse_writing_stages(where, view_on.__name__, pipeline.stages)


def check_concrete_bases(name: str, bases: Sequence[type]) -> None:
    """Refuses a model that derives from more than one concrete model (``bases``: its model bases)."""
    concrete = [
        base
        for base in bases
        if not type.__getattribute__(base, "__bsonic_options__").abstract
        and not any(other is not base and issubclass(other, base) for other in bases)
    ]
    if len(concrete) > 1:
        raise TypeError(
            f"{name}: a model can derive from one concrete model; declare the others abstract=True "
            f"({', '.join(base.__name__ for base in concrete)})"
        )


# ---- decorators ------------------------------------------------------------------------------

_MARK: Final = "__bsonic_marks__"
#: The marks that stand alone: a validator or an upgrade is no event, and stacks with no other mark.
_ALONE: Final = ("validator", "upgrade")


def _mark[F: Callable[..., Any]](function: F, mark: str) -> F:
    """The function with ``mark`` added to its marks: stacked decorators each add theirs (#83).

    A plain function is copied, so that each chain of decorators marks a function of its own: one
    function given to the decorators of two classes (``after_save(touch)`` in one,
    ``before_save(touch)`` in another) runs for its own class's events only.
    """
    target = getattr(function, "__func__", function)  # a classmethod or staticmethod
    marks: tuple[str, ...] = getattr(target, _MARK, ())
    if mark in marks:
        return function
    if type(target) is types.FunctionType:
        copied = types.FunctionType(
            target.__code__, target.__globals__, target.__name__, target.__defaults__, target.__closure__
        )
        functools.update_wrapper(copied, target)
        # The copy is the function, not a wrapper of it: it keeps the function's own __wrapped__
        # (a method under functools.wraps), so that inspect.signature() still follows it.
        wrapped = target.__dict__.get("__wrapped__", MISSING)
        if wrapped is MISSING:
            del copied.__dict__["__wrapped__"]
        else:
            copied.__dict__["__wrapped__"] = wrapped
        copied.__kwdefaults__ = target.__kwdefaults__
        setattr(copied, _MARK, (*marks, mark))
        return cast("F", type(function)(copied) if function is not target else copied)
    setattr(target, _MARK, (*marks, mark))
    return function


def validator[F: Callable[..., Any]](function: F) -> F:
    """Marks a method as a model validator: ``def check(self) -> None``, raising ``ValueError``.

    Validators check rules across fields. They run after the fields are validated, on
    construction, and before every write.

    Example::

        class Booking(bsonic.Model, collection="bookings"):
            starts: Attr[datetime]
            ends: Attr[datetime]

            @bsonic.validator
            def ends_after_start(self) -> None:
                if self.ends <= self.starts:
                    raise ValueError("ends must be after starts")
    """
    return _mark(function, "validator")


#: The validation context of what bsonic read or is about to write (an empty mapping, as no context
#: would be to a validator that reads one): :func:`is_stored_validation` and the check of input keys
#: of pydantic models know it by identity.
_STORED_CONTEXT: Final = types.MappingProxyType({})


def is_stored_validation(info: ValidationInfo) -> bool:
    """Whether a pydantic validator runs on bsonic's own values, rather than on input.

    bsonic validates a :class:`~bsonic.PydanticModel` with validators (or ``validate_reads=True``) as
    it reads a document, and validates an instance's values again before each write, so that model
    validators see changes made in place. Those validations pass a context of their own, which this
    tells from construction, ``model_validate()`` and assignments (with or without a context of the
    application's). A validator that derives a value from referenced documents, which only
    construction holds, computes it when this is ``False`` and the reference is fetched: a read
    fetches no reference before it validates, and the value read is the one stored. Assignments
    (``validate_assignment=True``) run the validators again with this ``False``, on instances read
    without their references too, so the ``fetched`` guard is needed with it.

    Example::

        class Order(bsonic.PydanticModel, collection="orders"):
            customer: bsonic.Ref[Customer]
            label: str = ""

            @pydantic.model_validator(mode="after")
            def derive_label(self, info: pydantic.ValidationInfo) -> Self:
                if not bsonic.is_stored_validation(info) and not self.label and self.customer.fetched:
                    self.label = self.customer.value.name  # built from an instance: Order(customer=ada)
                return self

    Args:
        info: The ``pydantic.ValidationInfo`` the validator takes.
    """
    return info.context is _STORED_CONTEXT


def upgrade[F: Callable[..., Any]](function: F) -> F:
    """Marks a classmethod that upgrades a stored document that its model cannot read.

    It receives the document as a ``dict`` (as bsonic decodes documents without a model) and returns
    it upgraded; bsonic decodes the result again. It runs only for documents that fail to decode,
    so those of the current shape stay on the fast path.

    Example::

        @bsonic.upgrade
        @classmethod
        def from_v1(cls, document: dict[str, Any]) -> dict[str, Any]:
            if isinstance(document.get("age"), str):  # version 1 stored ages as text
                document["age"] = int(document["age"])
            return document
    """
    return _mark(function, "upgrade")


def before_save[F: Callable[..., Any]](function: F) -> F:
    """Marks a method (sync or async) that runs before the instance is written by ``create()``,
    ``put()`` or ``save()``; it may change the instance, and raising aborts the write.

    The hook decorators stack: a method marked with several runs for each of their events.
    ``@bsonic.validator`` and ``@bsonic.upgrade`` stack with none of them.

    Example::

        class Plan(bsonic.Model, collection="plans"):
            price: Attr[int]

            @bsonic.after_save
            @bsonic.after_update
            @bsonic.after_delete
            async def evict(self) -> None:
                await cache.delete(f"plan:{self.id}")
    """  # noqa: D205
    return _mark(function, "before_save")


def after_save[F: Callable[..., Any]](function: F) -> F:
    """Marks a method (sync or async) that runs after the instance was written (see :func:`before_save`)."""
    return _mark(function, "after_save")


def before_update[F: Callable[..., Any]](function: F) -> F:
    """Marks a method (sync or async) that runs before an update of the instance; raising aborts it."""
    return _mark(function, "before_update")


def after_update[F: Callable[..., Any]](function: F) -> F:
    """Marks a method (sync or async) that runs after an update of the instance."""
    return _mark(function, "after_update")


def before_delete[F: Callable[..., Any]](function: F) -> F:
    """Marks a method (sync or async) that runs before the instance is deleted; raising aborts it."""
    return _mark(function, "before_delete")


def after_delete[F: Callable[..., Any]](function: F) -> F:
    """Marks a method (sync or async) that runs after the instance was deleted."""
    return _mark(function, "after_delete")


def after_load[F: Callable[..., Any]](function: F) -> F:
    """Marks a method (sync) that runs on each instance read from MongoDB."""
    return _mark(function, "after_load")


def collect_methods(
    cls: type,
) -> tuple[list[Callable[[Any], Any]], list[Callable[[dict[str, Any]], dict[str, Any]]], dict[str, list[Any]]]:
    """The validators, upgrades and hooks of a class, its bases' first, by name (overrides win)."""
    found: dict[str, tuple[tuple[str, ...], Any]] = {}
    for klass in reversed(cls.__mro__):
        for name, value in vars(klass).items():
            marks = getattr(getattr(value, "__func__", value), _MARK, None)
            if marks:
                found[name] = (marks, value)
            elif name in found:
                del found[name]  # overridden without the mark
    validators: list[Callable[[Any], Any]] = []
    upgrades: list[Callable[[dict[str, Any]], dict[str, Any]]] = []
    hooks: dict[str, list[Any]] = {}
    for name, (marks, value) in found.items():
        alone = next((mark for mark in marks if mark in _ALONE), None)
        if alone is not None and len(marks) > 1:
            others = ", ".join(f"@bsonic.{mark}" for mark in marks if mark != alone)
            raise TypeError(
                f"{cls.__name__}.{name}: @bsonic.{alone} stacks with no other decorator ({others}): "
                "give each its own method"
            )
        bound = getattr(cls, name)
        if alone == "validator":
            validators.append(bound)
        elif alone == "upgrade":
            if not isinstance(_vars_lookup(cls, name), classmethod):
                raise TypeError(f"{cls.__name__}.{name}: @bsonic.upgrade marks a classmethod")
            upgrades.append(bound)
        else:
            if "after_load" in marks and inspect.iscoroutinefunction(getattr(value, "__func__", value)):
                raise TypeError(
                    f"{cls.__name__}.{name}: @bsonic.after_load marks a synchronous method (it runs as documents "
                    "are read): make it a def, or give the async work a method of its own"
                )
            for mark in marks:
                hooks.setdefault(mark, []).append(bound)
    return validators, upgrades, hooks


def _vars_lookup(cls: type, name: str) -> Any:
    """The attribute ``name`` as a class of ``cls``'s MRO defines it (not bound)."""
    for klass in cls.__mro__:
        if name in vars(klass):
            return vars(klass)[name]
    return None


# ---- the metaclass ---------------------------------------------------------------------------

_ATTR_TEXT: Final = re.compile(r"\s*(?:[\w.]+\.)?Attr\[")
_CLASS_VAR_TEXT: Final = re.compile(r"\s*(?:[\w.]+\.)?ClassVar\b")

#: Names that fields cannot take: the model API's, and the metaclass's (`mro`).
_DOCUMENT_API: Final = frozenset({"to_document", "from_document", "copy", "validate", "to_dict", "mro"})
_MODEL_API: Final = _DOCUMENT_API | frozenset(
    {
        "create",
        "get",
        "get_or_raise",
        "find",
        "find_one",
        "aggregate",
        "save",
        "put",
        "delete",
        "update",
        "add",
        "increment",
        "decrement",
        "refresh",
        "is_loaded",
    }
)


def _is_attr(annotation: object) -> bool:
    if isinstance(annotation, str):  # from __future__ import annotations
        return _ATTR_TEXT.match(annotation) is not None
    forward = getattr(annotation, "__forward_arg__", None)  # a name defined later, on 3.14+
    if isinstance(forward, str):
        return _ATTR_TEXT.match(forward) is not None
    return typing.get_origin(annotation) is Attr


def _is_class_var(annotation: object) -> bool:
    if isinstance(annotation, str):
        return _CLASS_VAR_TEXT.match(annotation) is not None
    forward = getattr(annotation, "__forward_arg__", None)
    if isinstance(forward, str):
        return _CLASS_VAR_TEXT.match(forward) is not None
    return annotation is ClassVar or typing.get_origin(annotation) is ClassVar


def _own_annotations(namespace: dict[str, Any]) -> dict[str, object]:
    """The class body's annotations, before the class exists (its slots are declared first)."""
    if "__annotations__" in namespace:  # Python 3.12 and 3.13, or `from __future__ import annotations`
        return dict(namespace["__annotations__"])
    annotate = namespace.get("__annotate_func__") or namespace.get("__annotate__")
    if annotate is None or sys.version_info < (3, 14):
        return {}
    import annotationlib

    return dict(annotationlib.call_annotate_function(annotate, annotationlib.Format.FORWARDREF))


def _path_property(table: dict[type, Attr[Any]], name: str) -> property:
    # `table.get` is the getter: one lookup in C, rather than a Python function call. The table
    # maps the class (the only one this metaclass is the metaclass of) to its path.
    return property(table.get, doc=f"The path of the field {name}.")


def _defining_namespaces() -> tuple[dict[str, Any], dict[str, Any] | None]:
    """The global and local names where the class statement runs, for its annotations' names.

    The globals are the module's (or those ``exec()`` got); the locals, a function's (a snapshot),
    or ``None`` at module level.
    """
    frame = sys._getframe(2)
    if frame.f_locals is frame.f_globals:
        return frame.f_globals, None
    return frame.f_globals, dict(frame.f_locals)


def _check_name(value: object, what: str, where: str) -> str:
    if not isinstance(value, str) or not value or "$" in value or "\0" in value:
        raise TypeError(f"{where}: {what} must be a non-empty str without '$' and NUL, got {value!r}")
    return value


def _refuse_indexes_of_embedded(name: str, infos: Mapping[str, Declared]) -> None:
    """Refuses index options on the fields of an embedded document class, which declares no indexes.

    An abstract document class may declare them: a model that inherits its fields indexes them.
    """
    for attr, declared in infos.items():
        info = declared.info
        if not (info.unique or info.index or info.role == "ttl"):
            continue
        if info.role == "ttl":
            option, keywords = "bsonic.ttl()", ", expire_after=0"
        elif info.unique:
            option, keywords = "field(unique=True)", ", unique=True"
        else:
            option, keywords = "field(index=True)", ""
        index = f'bsonic.Index("<field>.{attr}"{keywords})'
        owner = declared.owner
        if owner is None:
            raise TypeError(
                f"{name}.{attr}: {option} declares an index, and {name} is an embedded document: declare {index} on "
                f"the models that embed {name}"
            )
        raise TypeError(
            f"{name}.{attr}: {option}, which {name} inherits from {owner.__name__}, declares an index, and {name} is "
            f"an embedded document: redeclare {attr} in {name} without it, and declare {index} on the models that "
            f"embed {name}"
        )


class _Factory:
    """The default of a parameter whose field has a default factory, shown as ``dataclasses`` shows it."""

    __slots__ = ()

    @override
    def __repr__(self) -> str:
        return "<factory>"


_FACTORY: Final = _Factory()


class _ConstructorSignature:
    """``inspect.signature()`` of a model or document class: the fields its constructor takes.

    A concrete class compiles its ``__init__`` as its first instance is built; before that,
    ``inspect.signature()`` would read the generic constructor's ``(**values)``. As a descriptor
    of the metaclass, this answers for the class from the start, the same before and after (#39).
    A class whose body, or a base's, defines ``__signature__`` or ``__init__`` keeps its own.
    """

    def __get__(self, cls: type | None, meta: type | None = None) -> inspect.Signature | None:
        return None if cls is None else _constructor_signature(cls)


def _constructor_signature(cls: type) -> inspect.Signature | None:
    """The fields that ``cls()`` takes, as keyword-only parameters; ``None``: the constructor's own."""
    options = type.__getattribute__(cls, "__dict__").get("__bsonic_options__")
    if options is None or options.abstract:
        return None
    init = type.__getattribute__(cls, "__init__")
    if init is not Document.__dict__["__init__"] and not getattr(init, "__bsonic_compiled__", False):
        return None  # a class of the application's defines __init__
    try:
        schema = schema_of(cls)
    except NameError:  # an annotation names a class not defined yet: the generic signature until it is
        return None
    if not all(spec.name.isidentifier() and not keyword.iskeyword(spec.name) for spec in schema.init_fields):
        return None  # a field no parameter can be named after (a keyword, in a class built with type())
    parameters = []
    for spec in schema.init_fields:
        _, _, how, payload = spec.step
        if how == REQUIRED:
            default = inspect.Parameter.empty
        elif how in (FACTORY, FACTORY_VALUES):
            default = _FACTORY
        else:  # a copy of a mutable default, which each instance gets a copy of
            default = _copy.deepcopy(payload) if how == COPY else payload
        parameters.append(
            inspect.Parameter(spec.name, inspect.Parameter.KEYWORD_ONLY, default=default, annotation=spec.annotation)
        )
    return inspect.Signature(parameters, return_annotation=None)


class ModelMeta(type):
    """The metaclass of models and embedded documents.

    It turns the fields that a class body annotates ``Attr[...]`` into slots, gives each concrete
    class a metaclass of its own whose properties return the fields' paths, and checks the class
    keywords.
    """

    __signature__ = _ConstructorSignature()

    def __new__(  # noqa: D102 - the class's documentation covers it
        mcs,
        name: str,
        bases: tuple[type, ...],
        namespace: dict[str, Any],
        /,
        *,
        abstract: bool = False,
        collection: str | None = None,
        database: str | None = None,
        entity: str | None = None,
        type_attribute: str | None = None,
        undeclared: Literal["keep", "forbid"] | None = None,
        on_decode_error: DecodeErrorPolicy | None = None,
        validate_reads: bool | None = None,
        change_stream_images: bool | None = None,
        repository: type[Repository[Any]] | None = None,
        store_none: bool | None = None,
        # Typed as Model.__init_subclass__ declares them: pyright checks the class keywords of a
        # class whose metaclass has a __new__ against it, and types a pipeline function's parameter.
        view_on: type[_Persistence] | None = None,
        pipeline: RawPipeline | Callable[[Aggregation[dict[str, Any]]], Aggregation[Any]] | None = None,
        timeseries: TimeSeries | None = None,
        **kwargs: Any,
    ) -> ModelMeta:
        library = bool(namespace.pop("__bsonic_library__", False))
        model_bases = [base for base in bases if isinstance(base, ModelMeta)]
        inherited = [type.__getattribute__(base, "__bsonic_options__") for base in model_bases]
        is_model = bool(namespace.pop("__bsonic_model__", False)) or any(options.is_model for options in inherited)
        where = name
        # Class keywords, with what the bases declare.
        options = resolve_options(
            name,
            inherited,
            is_model=is_model,
            library=library,
            abstract=abstract,
            collection=collection,
            database=database,
            entity=entity,
            type_attribute=type_attribute,
            undeclared=undeclared,
            on_decode_error=on_decode_error,
            validate_reads=validate_reads,
            change_stream_images=change_stream_images,
            repository=repository,
            store_none=store_none,
            view_on=view_on,
            pipeline=pipeline,
            timeseries=timeseries,
        )
        check_concrete_bases(where, model_bases)
        # The fields: the bases', then the class body's.
        infos: dict[str, Declared] = {}
        for base in reversed(model_bases):
            infos.update(type.__getattribute__(base, "__bsonic_infos__"))
        reserved = _MODEL_API if is_model else _DOCUMENT_API
        own: list[Declared] = []
        for attr, annotation in _own_annotations(namespace).items():
            if _is_class_var(annotation):
                continue
            if not _is_attr(annotation):
                # Type checkers take every other annotation for a constructor argument, too.
                raise TypeError(
                    f"{where}.{attr}: annotate fields as Attr[...] ({attr}: Attr[{_text(annotation)}]), and class "
                    "attributes as ClassVar[...]; other instance attributes need a slot (__slots__ = (...))"
                )
            if attr.startswith("_"):
                raise TypeError(f"{where}.{attr}: field names cannot start with '_'; use stored_name={attr!r}")
            if attr in reserved:
                raise TypeError(
                    f"{where}.{attr}: {attr} is a name of the model API; name the field differently and keep the "
                    f"stored name with field(stored_name={attr!r})"
                )
            value = namespace.pop(attr, MISSING)
            if isinstance(value, Stored):
                raise TypeError(f"{where}.{attr}: {attr} is both an annotated field and a stored property")
            info = value if isinstance(value, FieldInfo) else FieldInfo(default=value)
            declared = Declared(info, None)
            infos[attr] = declared
            own.append(declared)
        for attr, value in namespace.items():
            if not isinstance(value, Stored):
                _refuse_wrapped_stored(f"{where}.{attr}", value)
                continue
            if attr.startswith("_"):
                raise TypeError(f"{where}.{attr}: field names cannot start with '_'; use stored_name={attr!r}")
            if attr in reserved:
                raise TypeError(
                    f"{where}.{attr}: {attr} is a name of the model API; name the method differently and keep the "
                    f"stored name with bsonic.stored(stored_name={attr!r})"
                )
            if any(declared is infos.get(attr) for declared in own):
                raise TypeError(f"{where}.{attr}: {attr} is both an annotated field and a stored property")
            if not is_model and not abstract:
                raise TypeError(
                    f"{where}.{attr}: bsonic.stored stores a property of a model, and {where} is an embedded "
                    "document: declare the stored property on the models that embed it"
                )
            value.name = attr
            declared = Declared(value.info, None)
            infos[attr] = declared
            own.append(declared)
        if is_model:
            infos = resolve_id(where, infos, _DEFAULT_ID, unique="unique=True", index="index=True")
            for base in model_bases:
                check_same_id(where, base, infos)
        if not is_model and not abstract:
            _refuse_indexes_of_embedded(where, infos)
        for attr, value in namespace.items():
            if isinstance(value, FieldInfo):
                raise TypeError(f"{where}.{attr}: a field needs an annotation ({attr}: Attr[...] = field(...))")
            if attr in infos and not any(declared is infos[attr] for declared in own):
                raise TypeError(
                    f"{where}.{attr}: {attr} is a field of a base; redeclare it with an annotation "
                    f"({attr}: Attr[...] = field(default=...)) to change its default"
                )
        # Slots: the fields that no base keeps in a slot, and bsonic's own, in the first
        # concrete class (abstract classes have none, so that several can be combined).
        slotted: set[str] = set()
        for base in bases:
            for klass in base.__mro__:
                slotted.update(vars(klass).get("__slots__", ()))
        user_slots = namespace.get("__slots__", ())
        if isinstance(user_slots, str):
            user_slots = (user_slots,)
        if abstract:
            namespace["__slots__"] = tuple(user_slots)
        else:
            internal = _MODEL_SLOTS if is_model else _DOCUMENT_SLOTS
            namespace["__slots__"] = (
                tuple(attr for attr, declared in infos.items() if attr not in slotted and not _is_computed(declared))
                + tuple(slot for slot in internal if slot not in slotted)
                + tuple(user_slots)
            )
        meta: type = mcs
        tables: dict[str, dict[type, Attr[Any]]] = {}
        if not abstract:
            # A metaclass of the class's own: its properties answer `Model.field` with the path
            # (a metaclass's data descriptors come first in class attribute lookups, and never
            # in instance ones). A subclass's metaclass derives from its base's: only new fields
            # need a property.
            # Every field gets a property of this metaclass, which the subclasses' metaclasses
            # override with their own.
            tables = {attr: {} for attr in infos}  # filled once the class exists
            properties = {attr: _path_property(tables[attr], attr) for attr in infos}
            meta = type(
                f"{name}Meta", (mcs,), {"__module__": namespace.get("__module__", mcs.__module__), **properties}
            )
        globalns, localns = (None, None) if library else _defining_namespaces()
        cls = super().__new__(meta, name, bases, namespace, **kwargs)  # pyrefly: ignore[bad-argument-type]
        for declared in own:
            declared.owner = cls
        paths_of_class = {
            attr: Attr(
                cls,
                attr,
                declared.info.stored_name or attr,
                relative=not is_model,
            )
            for attr, declared in infos.items()
        }
        for attr, table in tables.items():
            table[cls] = paths_of_class[attr]
        if repository is not None:  # before the class counts as built: a refused one is no subclass of its base
            check_repository_model(cls, repository)
        type.__setattr__(cls, "__bsonic_infos__", infos)
        type.__setattr__(cls, "__bsonic_options__", options)
        type.__setattr__(cls, "__bsonic_paths__", paths_of_class)
        type.__setattr__(cls, "__bsonic_schema__", None)
        type.__setattr__(cls, "__bsonic_globalns__", globalns)
        type.__setattr__(cls, "__bsonic_localns__", localns)
        type.__setattr__(cls, "__bsonic_plan__", _core.DocumentPlan(cls, name))
        if abstract:
            # No slots to shadow: the paths are class attributes.
            for attr, path in paths_of_class.items():
                if attr not in slotted and not _is_computed(infos[attr]):  # a stored property answers itself
                    type.__setattr__(cls, attr, path)
        if is_model and "id" not in infos and infos:
            _hide_default_id(cls, next(iter(infos)))
        refuse_ref_id(cls, infos)
        check_declarations(cls, namespace, is_model=is_model, declares_collection=collection is not None)
        for value in namespace.values():
            if isinstance(value, ShardKey):
                # MongoDB moves a document whose shard key changes between shards: the fields stay.
                for key, _ in value.keys:
                    top = key.split(".", 1)[0]
                    declared_field = infos.get(top)
                    if declared_field is None:
                        close = difflib.get_close_matches(top, list(infos), n=1)
                        hint = f"; did you mean {close[0]!r}?" if close else ""
                        raise TypeError(f"{where}: the shard key names {key!r}, which is not a field{hint}")
                    if not declared_field.info.immutable:
                        # A copy: a base's field stays as it is for its other subclasses.
                        info = _copy.copy(declared_field.info)
                        info.immutable = True
                        infos[top] = Declared(info, declared_field.owner)
        if not library:
            # An annotation that names a class defined later: the schema is built on first use.
            with contextlib.suppress(NameError):
                schema_of(cls)
                if is_model and not abstract:
                    model_indexes(cls)  # refuses indexes that MongoDB would, now rather than at ensure_indexes()
        model_created(cls)  # the delete rules of references are found again (bsonic._delete_rules)
        return cls  # pyrefly: ignore[bad-return]


def _is_computed(declared: Declared) -> bool:
    """Whether a field is a stored property (``bsonic.stored``), which keeps no value of its own."""
    return declared.info.role == "computed"


#: The field ``id`` that ``bsonic.Model`` declares (an ``ObjectId``), set once it exists: a model
#: that declares another field the id has no field ``id`` (``resolve_id``).
_DEFAULT_ID: Declared | None = None


class _NoField:
    """The attribute ``id`` of a model whose id is another field: none, and a message that names the id."""

    __slots__ = ("id_name",)

    def __init__(self, id_name: str) -> None:
        self.id_name = id_name

    def __get__(self, instance: object, owner: type | None = None) -> Any:
        cls = owner if owner is not None else type(instance)
        raise AttributeError(
            f"{cls.__name__} has no field id: its id is the field {self.id_name} ({cls.__name__}.{self.id_name})"
        )


def refuse_ref_id(cls: type, infos: Mapping[str, Any]) -> None:
    """Sets what ``ref.id`` of a reference to ``cls`` raises (``__bsonic_ref_id__``, read by the native ``Ref``).

    A model that keeps its ``_id`` in a field of another name and declares a field named ``id``
    makes ``ref.id`` ambiguous: the reference holds the ``_id``, not that field, so it raises
    ``AttributeError`` naming ``ref.key`` and ``ref.value.id``. ``None`` for every other model.
    """
    names = iter(infos)
    id_name = next(names, None)
    message = None
    if id_name is not None and id_name != "id" and "id" in infos:
        name = cls.__name__
        message = (
            f"Ref[{name}].id: {name} keeps its _id in the field {id_name} and has a field named id, which a "
            f"reference does not hold: read ref.key for the stored _id ({name}.{id_name}), or ref.value.id for the "
            "field id once the reference is fetched (await ref.fetch())"
        )
    type.__setattr__(cls, "__bsonic_ref_id__", message)


def _hide_default_id(cls: type, id_name: str) -> None:
    """Hides a base's path ``id`` (``bsonic.Model``'s, or an abstract base's) on a model whose id is ``id_name``.

    An attribute ``id`` of the application's own (a property, a method) stays.
    """
    if hides_id(cls):
        type.__setattr__(cls, "id", _NoField(id_name))


def hides_id(cls: type) -> bool:
    """Whether the attribute ``id`` that ``cls`` inherits is the path of a field it does not have."""
    for klass in cls.__mro__:
        found = type.__getattribute__(klass, "__dict__").get("id")
        if found is not None:
            return isinstance(found, (Path, _NoField))
    return False


def _text(annotation: object) -> str:
    if isinstance(annotation, str):
        return annotation
    return getattr(annotation, "__name__", None) or repr(annotation)


# ---- instances -------------------------------------------------------------------------------


def _schema(instance: object) -> Schema:
    cls = type(instance)
    # Every class sets its own `__bsonic_schema__` (None until built), so this never finds a base's.
    return cls.__bsonic_schema__ or schema_of(cls)  # pyrefly: ignore[missing-attribute]


def _get(instance: object, name: str) -> Any:
    """A slot's value, or ``MISSING`` when it is empty."""
    try:
        return object.__getattribute__(instance, name)
    except AttributeError:
        return MISSING


def _plain(value: Any) -> Any:
    if isinstance(value, Document):
        return value.to_dict()
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_plain(item) for item in value]
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    return value


def _read_as(instance: object) -> int:
    """How a query read the instance: bits of ``_PARTIAL`` and ``_READ_ONLY`` (0: whole, or not read)."""
    try:
        return object.__getattribute__(instance, "_bsonic_read") or 0
    except AttributeError:
        _fill(instance, "_bsonic_read")
        return 0


def _unresolved(instance: object) -> Any:
    """The instance's write whose outcome is unknown (``repository._Unresolved``), or ``None``."""
    try:
        return object.__getattribute__(instance, "_bsonic_unresolved")
    except AttributeError:
        _fill(instance, "_bsonic_unresolved")
        return None


def _fill(instance: object, name: str) -> None:
    """Puts ``None`` in the empty state slot ``name`` of a model instance, as the model's ``__init__`` does.

    An instance read from a document, built by pydantic without the constructor (``model_validate()``,
    ``model_construct()``) or copied by pydantic (``model_copy()``) starts with these slots empty, and
    every read of an empty slot raises and catches an ``AttributeError``: about 0.3 µs, a twentieth
    of a create in a batch, which reads them several times. ``None`` means what the empty slot
    means (not read; no write whose outcome is unknown), so the instance's next reads of the slot
    find it at no cost.
    """
    if isinstance(instance, _Persistence):
        object.__setattr__(instance, name, None)


def _run_validators(instance: Any, schema: Schema, checks: Sequence[Callable[[Any], Any]] | None = None) -> None:
    """Runs the model validators (``checks``: those of them) on an instance, as before its writes.

    Raises:
        ValidationError: A validator raised ``ValueError``.
    """
    for check in schema.validators if checks is None else checks:
        try:
            check(instance)
        except ValueError as error:
            raise_invalid(type(instance), [FieldError("__model__", str(error))])
        except FieldNotLoadedError:
            # A validator of the whole instance that reads a field a partial read left out has
            # nothing to judge: the stored value, which it would read, is not here to change.
            if not _read_as(instance) & _PARTIAL:
                raise


#: A problem that validating a document read found: its path (field names, positions and
#: :class:`~bsonic._schema.Key` s of dicts) and what is wrong.
type _Problem = tuple[tuple[str | int, ...], str]


def read_problems(instance: Any) -> list[_Problem] | None:
    """Validates an instance as it is read (``validate_reads=True``), as constructing it would.

    Each field is checked with its constraints and validators, and normalized as they make it;
    embedded documents are validated too, and then the model validators run. The decoder calls
    this with each top-level instance it builds.

    Returns:
        ``None``, or what is wrong (the decoder raises ``DocumentDecodeError`` with it).
    """
    problems: list[_Problem] = []
    _read_problems(instance, (), problems)
    return problems or None


def _read_problems(instance: Any, prefix: tuple[str | int, ...], problems: list[_Problem]) -> None:
    schema = _schema(instance)
    found = len(problems)
    for spec in schema.fields.values():
        value = _get(instance, spec.name)
        if value is MISSING:
            continue
        where = (*prefix, spec.name)
        try:
            checked = spec.check(value)
        except Invalid as error:
            problems.extend(((*where, *path), message) for path, message in error.problems)
            continue
        except ValueError as error:
            problems.append((where, str(error)))
            continue
        if checked is not value:
            object.__setattr__(instance, spec.name, checked)
        _read_nested(checked, where, problems)
    if len(problems) == found:
        for check in schema.validators:
            try:
                check(instance)
            except ValueError as error:
                problems.append(((*prefix, "__model__"), str(error)))
            except FieldNotLoadedError:
                if not _read_as(instance) & _PARTIAL:  # (as in _run_validators)
                    raise


def _earlier_values(instance: Any, schema: Schema, name: str) -> dict[str, Any]:
    """The values of the fields that the constructor sets before ``name``: what a factory of one parameter gets."""
    values: dict[str, Any] = {}
    for earlier, _, _, _ in schema.init_steps:
        if earlier == name:
            break
        values[earlier] = getattr(instance, earlier)
    return values


def _unexpected(cls: type, schema: Schema, values: Mapping[str, Any]) -> typing.NoReturn:
    """Raises the ``TypeError`` of the keyword arguments of a constructor that take no field."""
    unknown = next(iter(values))
    if unknown in schema.declared and unknown not in schema.fields:
        raise TypeError(
            f"{cls.__name__}.{unknown} is a stored property: it computes its value from the fields; do not pass it"
        )
    if unknown in schema.fields:
        raise TypeError(f"{cls.__name__}.{unknown} is set when the document is written; do not pass it")
    raise TypeError(f"{cls.__name__}() got an unexpected keyword argument {unknown!r}")


def _compile_init(cls: type, schema: Schema, generic: Callable[..., None]) -> Callable[..., None] | None:
    """The ``__init__`` of a concrete class: what ``generic`` does, written out for its fields.

    It takes the fields as keyword parameters, and the same steps in the same order, with the
    same checks and errors; but it sets a value that its field's check would return as it is
    without calling the check (:func:`~bsonic._schema.exact_test`), as most values are. Building
    1,000 instances of the model of ``scripts/benchmark.py`` (ten fields) took a third less time:
    2.1 ms, against 3.1 ms. An instance of a subclass that has no ``__init__`` of its own yet goes
    through ``generic``, which compiles the subclass's. ``None`` for a class with a field that no
    parameter can be named after (a keyword, in a class built with ``type()``).

    Field names never start with ``_`` (the metaclass refuses them), so the names of the code, all
    of which do, never meet one; builtins are bound to such names too, since a field may be named
    ``type``.
    """
    steps = schema.init_steps
    if not all(name.isidentifier() and not keyword.iskeyword(name) for name, _, _, _ in steps):
        return None
    names: dict[str, Any] = {
        "_cls": cls,
        "_generic": generic,
        "_schema": schema,
        "_set": object.__setattr__,
        "_type": type,
        "_ValueError": ValueError,
        "_M": MISSING,
        "_FieldError": FieldError,
        "_Invalid": Invalid,
        "_field_errors": field_errors,
        "_raise_invalid": raise_invalid,
        "_deepcopy": _copy.deepcopy,
        "_getattr": getattr,
        "_unexpected": _unexpected,
        "_run_validators": _run_validators,
    }
    bound: dict[int, str] = {}

    def bind(value: Any) -> str:
        name = bound.get(id(value))
        if name is None:
            name = bound[id(value)] = f"_o{len(bound)}"
            names[name] = value
        return name

    parameters = "".join(f"{name}=_M, " for name, _, _, _ in steps)
    passed = ", ".join(f"({name!r}, {name})" for name, _, _, _ in steps)
    lines = [
        f"def __init__(_self, /, *, {parameters}**_values):" if steps else "def __init__(_self, /, **_values):",
        "    if _type(_self) is not _cls:",
        f"        _values.update((_name, _value) for _name, _value in ({passed}{',' if len(steps) == 1 else ''}) "
        "if _value is not _M)"
        if steps
        else "        pass",
        "        return _generic(_self, **_values)",
        "    _set(_self, '_bsonic_extra', None)",
    ]
    if type.__getattribute__(cls, "__bsonic_options__").is_model:
        lines.append("    _set(_self, '_bsonic_unresolved', None)")  # no write of it whose outcome is unknown
        lines.append("    _set(_self, '_bsonic_read', None)")  # not read
    lines.append("    _errors = None")
    for position, (name, check, how, payload) in enumerate(steps):
        spec = schema.fields[name]
        key = repr(name)
        # A field with constraints or validators runs its check on every value.
        test = exact_test(spec.type, name, bind) if check is spec.type.check else None
        if how == FACTORY_VALUES:
            # Called with the values of the earlier fields, which are set: unless one was invalid.
            earlier = ", ".join(f"{step[0]!r}: _getattr(_self, {step[0]!r})" for step in steps[:position])
            lines += [
                f"    if {name} is _M and _errors is None:",
                f"        {name} = {bind(payload)}({{{earlier}}})",
                f"    if {name} is not _M:",
            ]
            tail = [f"if {test}:", f"    _set(_self, {key}, {name})", "else:"] if test is not None else []
            margin = "    " if test is not None else ""
            tail += [
                f"{margin}try:",
                f"{margin}    {name} = {bind(check)}({name})",
                f"{margin}except (_ValueError, _Invalid) as _error:",
                f"{margin}    if _errors is None:",
                f"{margin}        _errors = []",
                f"{margin}    _errors.extend(_field_errors({key}, _error, {name}))",
                f"{margin}else:",
                f"{margin}    _set(_self, {key}, {name})",
            ]
            lines += [f"        {line}" for line in tail]
            continue
        lines.append(f"    if {name} is _M:")
        if how == DEFAULT:  # checked when the class was created
            lines.append(f"        _set(_self, {key}, {bind(payload)})")
        elif how == COPY:
            lines.append(f"        _set(_self, {key}, _deepcopy({bind(payload)}))")
        elif how == REQUIRED:
            lines += [
                "        if _errors is None:",
                "            _errors = []",
                f"        _errors.append(_FieldError({key}, 'is required'))",
            ]
        else:  # FACTORY: its value is checked as a value passed is
            lines.append(f"        {name} = {bind(payload)}()")
        indent = "        "
        if test is not None:
            lines += [
                f"    {'if' if how == FACTORY else 'elif'} {test}:",
                f"        _set(_self, {key}, {name})",
                "    else:",
            ]
        elif how != FACTORY:
            lines.append("    else:")
        else:
            indent = "    "
        lines += [
            f"{indent}try:",
            f"{indent}    {name} = {bind(check)}({name})",
            f"{indent}except (_ValueError, _Invalid) as _error:",
            f"{indent}    if _errors is None:",
            f"{indent}        _errors = []",
            f"{indent}    _errors.extend(_field_errors({key}, _error, {name}))",
            f"{indent}else:",
            f"{indent}    _set(_self, {key}, {name})",
        ]
    lines += [
        "    if _values:",
        "        _unexpected(_cls, _schema, _values)",
        "    if _errors:",
        "        _raise_invalid(_cls, _errors)",
    ]
    if schema.validators:
        lines.append("    _run_validators(_self, _schema)")
    source = "\n".join(lines) + "\n"
    name = f"<bsonic __init__ of {cls.__module__}.{cls.__qualname__}"
    filename = f"{name}>"
    count = 1
    while True:  # the source, for tracebacks, under a name no other source has (a class may be defined twice)
        entry = (len(source), None, source.splitlines(keepends=True), filename)
        if linecache.cache.setdefault(filename, entry) == entry:
            break
        count += 1
        filename = f"{name} {count}>"
    exec(compile(source, filename, "exec"), names)  # noqa: S102 - field names are identifiers, values bound names
    init = names["__init__"]
    init.__qualname__ = f"{cls.__qualname__}.__init__"
    init.__module__ = cls.__module__
    init.__bsonic_compiled__ = True
    return init


def _read_nested(value: Any, where: tuple[str | int, ...], problems: list[_Problem]) -> None:
    """Validates the embedded documents in a value (in lists, tuples and dicts too)."""
    if isinstance(value, Document):
        _read_problems(value, where, problems)
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _read_nested(item, (*where, index), problems)
    elif isinstance(value, dict):
        for key, item in value.items():
            _read_nested(item, (*where, Key(key)), problems)


# Type checkers recognize `dataclass_transform` only when it decorates the class itself.
@dataclass_transform(kw_only_default=True, field_specifiers=(field, id_field, created_at, updated_at, version, ttl))
class Document(metaclass=ModelMeta, abstract=True):
    """An embedded document: fields like a model's, stored inside another document.

    It has no collection, no id and no persistence methods. Documents nest to any depth, in lists
    and in dicts. A document read from a stored document keeps the keys its class does not
    declare and writes them back; one that the application builds writes only its fields.

    Example::

        class Address(bsonic.Document):
            street: Attr[str]
            city: Attr[str]


        class User(bsonic.Model, collection="users"):
            name: Attr[str]
            address: Attr[Address | None] = field(default=None)
    """

    __slots__ = ()
    __bsonic_library__ = True

    # _core's name resolves at runtime, as typing.get_type_hints() of every model needs (#522).
    __bsonic_plan__: ClassVar[_core.DocumentPlan]
    __bsonic_options__: ClassVar[ModelOptions]
    __bsonic_schema__: ClassVar[Schema | None]

    @classmethod
    def __get_pydantic_core_schema__(cls, source: Any, handler: Any, /) -> Any:
        """Refuses a native document in a pydantic model with what to write (see ``bsonic._pydantic.native_schema``)."""
        from bsonic._pydantic import native_schema

        return native_schema(source, handler)

    if TYPE_CHECKING:

        def __init_subclass__(
            cls, *, abstract: bool = False, undeclared: Literal["keep", "forbid"] = ..., store_none: bool = ...
        ) -> None:
            """The class keywords (see :class:`Model`)."""

    else:

        def __init__(self, /, **values: Any) -> None:
            cls = type(self)
            schema = _schema(self)
            if schema.abstract:
                raise TypeError(f"{cls.__name__} is abstract: create instances of its subclasses")
            generic = Document.__dict__["__init__"]
            resolved = type.__getattribute__(cls, "__init__")
            if resolved is generic or getattr(resolved, "__bsonic_compiled__", False):
                # No class of the application's defines __init__: the class gets one of its own.
                init = _compile_init(cls, schema, generic)
                if init is not None:
                    type.__setattr__(cls, "__init__", init)
                    init(self, **values)
                    return
            errors: list[FieldError] | None = None
            set_slot = object.__setattr__
            set_slot(self, "_bsonic_extra", None)
            if type.__getattribute__(cls, "__bsonic_options__").is_model:
                set_slot(self, "_bsonic_unresolved", None)  # no write of it whose outcome is unknown
                set_slot(self, "_bsonic_read", None)  # not read
            for name, check, how, payload in schema.init_steps:
                value = values.pop(name, MISSING)
                if value is MISSING:
                    if how == DEFAULT:  # checked when the class was created
                        set_slot(self, name, payload)
                        continue
                    if how == COPY:
                        set_slot(self, name, _copy.deepcopy(payload))
                        continue
                    if how == REQUIRED:
                        if errors is None:
                            errors = []
                        errors.append(FieldError(name, "is required"))
                        continue
                    if how == FACTORY_VALUES:
                        if errors is not None:
                            continue  # an earlier field is invalid: the factory is not called (as pydantic's)
                        value = payload(_earlier_values(self, schema, name))
                    else:
                        value = payload()
                try:
                    value = check(value)
                except (ValueError, Invalid) as error:
                    if errors is None:
                        errors = []
                    errors.extend(field_errors(name, error, value))
                    continue
                set_slot(self, name, value)
            if values:
                _unexpected(cls, schema, values)
            if errors:
                raise_invalid(cls, errors)
            if schema.validators:
                _run_validators(self, schema)

        def __setattr__(self, name: str, value: Any) -> None:
            spec = _schema(self).fields.get(name)
            if spec is None:
                if name.startswith("_bsonic_"):
                    raise AttributeError(f"{name} is bsonic's")
                object.__setattr__(self, name, value)
                return
            try:
                value = spec.check(value)
            except (ValueError, Invalid) as error:
                raise_invalid(type(self), field_errors(name, error, value))
            object.__setattr__(self, name, value)

        def __delattr__(self, name: str) -> None:
            if name in _schema(self).fields:
                raise AttributeError(
                    f"{type(self).__name__}.{name}: fields cannot be deleted; assign None (an optional field) "
                    "or remove the stored key with an update"
                )
            object.__delattr__(self, name)

        def __getattr__(self, name: str) -> Any:
            # Called only when a slot is empty, or for a name that is no attribute: reads of
            # values never get here.
            cls = type(self)
            schema = type.__getattribute__(cls, "__dict__").get("__bsonic_schema__")
            spec = schema.fields.get(name) if schema is not None else None
            if spec is None:
                if schema is not None and name in schema.declared:
                    # A stored property raised AttributeError (a field it reads was not read), which
                    # Python answers by calling this: run it again, to raise its own error.
                    return _vars_lookup(cls, name).fget(self)
                if name == "id" and schema is not None and schema.id is not None:  # its id has another name
                    _NoField(schema.id.name).__get__(self, cls)
                raise AttributeError(f"{cls.__name__!r} object has no attribute {name!r}")
            if spec.role in _AUTOMATIC:
                raw = _get(self, "_bsonic_raw")
                if raw is not MISSING and raw is not None and not _read_as(self) & _PARTIAL:
                    # Read whole from a document that lacks the field (a projection says so below).
                    sets = (
                        "put() sets it"
                        if spec.role == "created_at"
                        else "the next write of the document that changes something sets it"
                    )
                    raise FieldNotLoadedError(
                        f"{cls.__name__}.{name}: the stored document has no {name} (it was written before the field "
                        f"existed); {sets}"
                    )
                if raw is MISSING or raw is None:
                    raise FieldNotLoadedError(
                        f"{cls.__name__}.{name} is set when the document is written; this instance was not written yet"
                    )
            raise FieldNotLoadedError(
                f"{cls.__name__}.{name} was not read: a projection left it out (read the document with the field, "
                "or refresh() the instance)"
            )

    @override
    def __repr__(self) -> str:
        parts = []
        for spec in _schema(self).fields.values():
            if not spec.info.repr or spec.info.secret:
                continue
            value = _get(self, spec.name)
            if value is not MISSING:
                parts.append(f"{spec.name}={value!r}")
        return f"{type(self).__name__}({', '.join(parts)})"

    @override
    def __eq__(self, other: object) -> bool:
        if type(other) is not type(self):
            return NotImplemented
        return all(_get(self, name) == _get(other, name) for name in _schema(self).fields)

    __hash__: ClassVar[None] = None  # type: ignore[assignment]  # pyrefly: ignore[bad-override] - mutable

    def to_dict(self) -> dict[str, Any]:
        """The field values by Python name; embedded documents become dicts, sets lists.

        Fields that a partial read left out, and automatic fields not written yet, are left out.
        """
        result: dict[str, Any] = {}
        schema = _schema(self)
        for name in schema.fields:
            value = _get(self, name)
            if value is not MISSING:
                result[name] = _plain(value)
        for spec in schema.computed:  # as pydantic's model_dump() has computed fields
            with contextlib.suppress(FieldNotLoadedError):  # a partial instance lacks a field it reads
                result[spec.name] = _plain(getattr(self, spec.name))
        return result

    def to_document(self) -> dict[str, Any]:
        """The document as bsonic stores it: stored names, and values as stored (enums as their values).

        Raises:
            InvalidDocumentError: A value is not of its field's type (a list appended to after
                validation, say).
        """
        schema = _schema(self)
        return _core.encode_model(schema.plan, self, stored_values(schema, self)).decode()

    @classmethod
    def from_document(cls, document: Mapping[str, Any]) -> Self:
        """An instance of a stored document (the inverse of :meth:`to_document`), unbound.

        Polymorphic models return an instance of the class the document's entity names. The
        document may come from outside MongoDB (a cache, an export), so its keys are checked at
        every level as those of a ``dict`` field are, also after an upgrade; keys that a read finds
        are kept whatever they are. It takes the id, the version, the timestamps and the type
        attribute as stored, so it is not for request bodies: validate those with the constructor
        (or ``model_validate()``), which refuses them.

        Raises:
            InvalidDocumentError: A key is empty, starts with ``$`` or contains ``.``: MongoDB would
                read it as an operator or a path once the instance is written.
            DocumentDecodeError: The document does not fit the model (``@bsonic.upgrade``
                methods get a chance to upgrade it first).
        """
        schema = schema_of(cls)
        data = _core.encode(document, strict=True)
        return _decode(cls, schema, data)

    def validate(self) -> None:
        """Validates every field (types, constraints, validators) and the model validators.

        Raises:
            ValidationError: With ``.errors`` listing every problem.
        """
        schema = _schema(self)
        errors: list[FieldError] = []
        for spec in schema.fields.values():
            value = _get(self, spec.name)
            if value is MISSING:
                continue
            try:
                checked = spec.check(value)
            except (ValueError, Invalid) as error:
                errors.extend(field_errors(spec.name, error, value))
                continue
            if checked is not value:
                object.__setattr__(self, spec.name, checked)
        if errors:
            raise_invalid(type(self), errors)
        _run_validators(self, schema)

    def copy(self, **changes: Any) -> Self:
        """A new, unsaved instance with the same values, some of them changed (validated).

        Automatic fields (``created_at``, ``updated_at``, ``version``) start empty, as in a new
        instance, and undeclared keys are left behind. The id is kept: pass ``id=`` for a new
        document (``user.copy(id=bsonic.ObjectId())``). ``copy.copy()`` and ``copy.deepcopy()``
        make exact duplicates instead.

        Raises:
            TypeError: ``changes`` names something that is not a field.
            ValueError: The instance holds only the fields a projection read.
            ValidationError: A changed value is invalid.
        """
        schema = _schema(self)
        unknown = [name for name in changes if name not in schema.fields]
        if unknown:
            raise TypeError(f"{type(self).__name__}.copy() got unexpected field(s) {', '.join(map(repr, unknown))}")
        clone = object.__new__(type(self))
        object.__setattr__(clone, "_bsonic_extra", None)
        memo: dict[int, Any] = {id(self): clone}
        for spec in schema.fields.values():
            value = _get(self, spec.name)
            if spec.role in _AUTOMATIC:
                continue
            if value is MISSING:
                raise ValueError(
                    f"{type(self).__name__}.copy(): this instance holds only the fields a projection read, so a copy "
                    "would hold made-up values of the others: refresh() it first"
                )
            object.__setattr__(clone, spec.name, _copy.deepcopy(value, memo))
        for name, value in changes.items():
            setattr(clone, name, value)
        return clone

    def __copy__(self) -> Self:
        clone = object.__new__(type(self))
        for name, value in _slots(self):
            object.__setattr__(clone, name, value)
        return clone

    def __deepcopy__(self, memo: dict[int, Any]) -> Self:
        clone = object.__new__(type(self))
        memo[id(self)] = clone
        for name, value in _slots(self):
            object.__setattr__(clone, name, value if name == "_bsonic_repo" else _copy.deepcopy(value, memo))
        return clone

    def __replace__(self, **changes: Any) -> Self:
        """``copy.replace(instance, **changes)``: a duplicate with some fields changed, validated.

        Like ``copy.copy()``, the duplicate is shallow and keeps what the instance knows about its
        stored document, so saving it writes the changes to that document.

        Raises:
            TypeError: ``changes`` names something that is not a field.
            ValidationError: A changed value is invalid, or a model validator refuses the result.
        """
        schema = _schema(self)
        unknown = [name for name in changes if name not in schema.fields]
        if unknown:
            raise TypeError(
                f"copy.replace() of {with_article(type(self).__name__)} got unexpected field(s) {', '.join(unknown)}"
            )
        clone = _copy.copy(self)
        errors: list[FieldError] = []
        for name, value in changes.items():
            try:
                object.__setattr__(clone, name, schema.fields[name].check(value))
            except (ValueError, Invalid) as error:
                errors.extend(field_errors(name, error, value))
        if errors:
            raise_invalid(type(self), errors)
        _run_validators(clone, schema)
        return clone

    def __getstate__(self) -> dict[str, Any]:
        # The repository (a client) stays behind: an unpickled instance is unbound.
        return {name: value for name, value in _slots(self) if name != "_bsonic_repo"}

    def __setstate__(self, state: Mapping[str, Any]) -> None:
        fields = _schema(self).fields
        for name, value in state.items():
            if name in fields or name.startswith("_bsonic_"):
                object.__setattr__(self, name, value)


def _slots(instance: object) -> list[tuple[str, Any]]:
    """The slots of an instance that hold a value: fields and bsonic's own."""
    found = []
    for klass in type(instance).__mro__:
        for name in vars(klass).get("__slots__", ()):
            value = _get(instance, name)
            if value is not MISSING:
                found.append((name, value))
    return found


def _decode(cls: type, schema: Schema, data: bytes) -> Any:
    """A document given to ``from_document()``, as an instance of ``cls`` (upgraded after a failure)."""
    plan = schema.plan
    keep_raw = type.__getattribute__(cls, "__bsonic_options__").is_model
    try:
        return _core.decode_model(plan, data, keep_raw=keep_raw)
    except DocumentDecodeError as error:
        if not schema.upgrades:
            raise
        failure = error
    document = _core.decode(data)
    try:
        for step in schema.upgrades:
            document = step(document)
    except (ValueError, TypeError, KeyError) as error:  # the upgrade cannot read the document either
        raise failure from error
    if not isinstance(document, Mapping):
        raise failure
    # Checked as the given document was: an upgrade may make keys of its values (from_document()'s
    # document may come from outside MongoDB), and the instance keeps these bytes as what is stored.
    upgraded = _core.encode(document, strict=True)
    try:
        return _core.decode_model(plan, upgraded, keep_raw=keep_raw)
    except DocumentDecodeError:
        raise failure from failure.__cause__


def undeclared(instance: Document | _Persistence | Any) -> dict[str, Any]:
    """The keys of the stored document that the instance's class does not declare, with their values.

    They are decoded as bsonic decodes documents without a model. ``put()`` writes them back, and
    ``save()`` leaves them alone. The dict is a copy. ``instance`` is a model's or a document's, or
    a pydantic model's that bsonic read (an ``extra="allow"`` one keeps them in ``model_extra``
    instead, but for a key that is also a field's alias).
    """
    if not isinstance(instance, (Document, _Persistence)) and not is_pydantic(type(instance)):
        raise TypeError(f"undeclared() takes a model or document instance, got {type(instance).__name__}")
    extra = _get(instance, "_bsonic_extra")
    if extra is MISSING and is_pydantic(type(instance)) and not isinstance(instance, _Persistence):
        # A plain pydantic model with `extra="allow"` keeps them among its private attributes:
        # its validated assignments move the rest of its `__dict__` to its extra values, which a
        # request sets, and where bsonic's own state therefore never is.
        private = _get(instance, "__pydantic_private__")
        if isinstance(private, dict):
            extra = private.get("_bsonic_extra", MISSING)
    return {} if extra is MISSING or extra is None else dict(extra)


# ---- how the persistence methods find their repository ----------------------------------------

#: How the classmethods of models are called, for the messages of wrong calls.
_USAGE: Final = {
    "create": "`await {name}.create(client, field=value, ...)`; to write an instance, `await instance.create(client)`",
    "instance.create": "`await instance.create(client)`",
    "get": "`await {name}.get(client, id)`",
    "get_or_raise": "`await {name}.get_or_raise(client, id)`",
    "find": "`{name}.find(client, {name}.field == value, ...)`",
    "find_one": "`await {name}.find_one(client, {name}.field == value, ...)`",
    "aggregate": "`{name}.aggregate(client).match({name}.field == value)...`",
}

#: Where the client of model calls without one comes from, for the messages of calls without one.
_SET_CLIENT: Final = "set one with `with bsonic.use(client):` or `bsonic.set_default_client(client)`"


def _not_a_client(model: type, method: str, value: object) -> TypeError:
    """The error of a classmethod whose first positional argument is neither a client nor what may come first."""
    usage = _USAGE[method].format(name=model.__name__)
    return TypeError(
        f"{model.__name__}.{method}() takes a bsonic.Client (or a bsonic.Session) first, got "
        f"{type(value).__name__}: {usage}"
    )


def _model_on[M: _Persistence](model: type[M], client: object, method: str) -> Repository[M]:
    """``client.model(model)`` (or ``session.model(model)``), for the classmethod ``method`` of ``model``.

    Raises:
        TypeError: ``client`` is not a ``bsonic.Client`` or a ``bsonic.Session``.
    """
    if not isinstance(client, (Client, Session)):
        raise _not_a_client(model, method, client)
    return client.model(model)


def _default_model[M: _Persistence](model: type[M], method: str) -> Repository[M]:
    """``client.model(model)`` of the current client, for the classmethod ``method`` called without one.

    Raises:
        TypeError: No ``bsonic.use()`` scope is active and no process-wide default is set.
    """
    client = _current_client()
    if client is None:
        usage = _USAGE[method].format(name=model.__name__)
        name = "create" if method == "instance.create" else method
        raise TypeError(f"{model.__name__}.{name}() needs a client: pass one ({usage}), or {_SET_CLIENT}")
    return client.model(model)


def _repository_of(instance: _Persistence, method: str) -> Repository[Any]:
    """The repository that last read or wrote ``instance``, else ``client.model()`` of the current client.

    A session's repository until the session ended, then the same repository without it.

    Raises:
        RuntimeError: No repository read or wrote it, and no client is set.
    """
    repository = _get(instance, "_bsonic_repo")
    if repository is MISSING or repository is None:
        client = _current_client()
        if client is not None:
            return client.model(type(instance))
        name = type(instance).__name__
        call = (
            "update(instance, ...)" if method in ("increment", "decrement", "add", "update") else f"{method}(instance)"
        )
        if method == "save":
            call = "create(instance)"
        raise RuntimeError(
            f"{name}.{method}(): this instance is not bound to a repository (none read or wrote it; new instances, "
            f"copies and unpickled instances are not) and no client is set: use `await client.model({name}).{call}` "
            f"once, which binds it, or {_SET_CLIENT}"
        )
    session = repository.session
    if session is not None and session.ended:
        return repository._outside()
    return repository


def _instance_repository(instance: _Persistence, client: object, method: str) -> Repository[Any]:
    """Where an instance method writes: ``client.model(Model)`` of the client or session passed, else its own.

    Without a client, that is :func:`_repository_of`.

    Given a session, the write runs in it (and its transaction), and binds the instance to it, as
    ``session.model(Model).save(instance)`` does.

    Raises:
        TypeError: ``client`` is not a ``bsonic.Client`` or a ``bsonic.Session``, or the method was
            called on the class (``Model.update(client, ...)``), with something else in place of the instance.
        RuntimeError: No client is passed, no repository read or wrote the instance, and no client is set.
    """
    if not isinstance(instance, _Persistence):
        by_id = f"; by id, `await client.model(Model).{method}(id, ...)`" if method == "update" else ""
        raise TypeError(
            f"{method}() is a method of model instances, called on the class with "
            f"{with_article(type(instance).__name__)} in "
            f"place of the instance: `await instance.{method}(...)`{by_id}"
        )
    if client is None:
        return _repository_of(instance, method)
    if not isinstance(client, (Client, Session)):
        raise TypeError(
            f"{type(instance).__name__}.{method}() of an instance takes a bsonic.Client or a bsonic.Session first, "
            f"got {type(client).__name__}: `await instance.{method}(session)`, or `await instance.{method}()`"
        )
    return client.model(type(instance))


def _actions_of(instance: _Persistence, actions: Sequence[object]) -> tuple[UpdateAction | RawPipeline, ...]:
    """The update actions of ``instance.update(...)`` after its client, checked before any I/O.

    Raises:
        TypeError: An action is neither an update action nor a ``raw_pipeline()``: a client, a
            session or ``None`` after the first position, or any other value.
    """
    name = type(instance).__name__
    for action in actions:
        if isinstance(action, (UpdateAction, RawPipeline)):
            continue
        if action is None or isinstance(action, (Client, Session)):
            raise TypeError(
                f"{name}.update() of an instance takes the client or session first, then the update actions, got "
                f"{type(action).__name__} among the actions: `await instance.update(session, {name}.field.set(value))`"
            )
        raise TypeError(
            f"{name}.update() takes update actions ({name}.field.set(value)) or one bsonic.raw_pipeline(), got "
            f"{type(action).__name__}"
        )
    return cast("tuple[UpdateAction | RawPipeline, ...]", tuple(actions))


def _path_of(instance: _Persistence, path: object, method: str) -> Path[Any]:
    if not isinstance(path, Path):
        raise TypeError(
            f"{type(instance).__name__}.{method}() takes a path of the model ({type(instance).__name__}.field), got "
            f"{type(path).__name__}"
        )
    return path


async def _create_from_values(model: Any, /, *args: Any, **kwargs: Any) -> Any:
    """``Model.create(client, **values)``: builds an instance and inserts it as a new document.

    It is ``await client.model(Model).create(Model(**values))``: the values are validated as
    constructor arguments, the insert fails when the id is taken, and the instance returned is
    bound to ``client.model(Model)``. The client comes first and positionally, so a field may be
    named ``client``. Without one, ``await Model.create(**values)`` uses the current client
    (:func:`bsonic.use`, else :func:`bsonic.set_default_client`).

    Raises:
        DocumentAlreadyExistsError: A document has the id.
        ValidationError: A value is invalid, before any I/O.
        TypeError: Before any I/O: the first positional argument is not a ``bsonic.Client`` or a
            ``bsonic.Session``, no client is passed or set, or a value is positional.
    """
    if not args:
        repository = _default_model(model, "create")
    else:
        repository = _model_on(model, args[0], "create")  # field values are keywords: only the client comes first
        if len(args) > 1:
            usage = _USAGE["create"].format(name=model.__name__)
            raise TypeError(f"{model.__name__}.create() takes field values as keyword arguments: {usage}")
    return await repository.create(model(**kwargs))


async def _create_instance(instance: Any, client: Any = MISSING, /) -> Any:
    """``instance.create(client)``: inserts this instance as a new document and binds it.

    Without a client, ``await instance.create()`` uses the current client (:func:`bsonic.use`,
    else :func:`bsonic.set_default_client`).

    Raises:
        DocumentAlreadyExistsError: A document has the id.
        TypeError: ``client`` is not a ``bsonic.Client`` or a ``bsonic.Session``, or no client is
            passed or set, before any I/O.
    """
    if client is MISSING:
        return await _default_model(type(instance), "instance.create").create(instance)
    return await _model_on(type(instance), client, "create").create(instance)


class _CreateMethod:
    """``create`` of models: ``Model.create([client], **values)`` on the class, ``instance.create([client])``.

    Type checkers see the overloads in :class:`Model` instead (they type the class form with the
    model's constructor, which a descriptor's ``__get__`` cannot do for mypy).
    """

    __slots__ = ()

    def __get__(self, instance: Any, owner: Any = None, /) -> Any:
        if instance is None:
            return types.MethodType(_create_from_values, owner)
        return types.MethodType(_create_instance, instance)


def _delete_on_the_class(model: Any, /, *args: Any, **options: Any) -> Any:
    """``Model.delete(...)`` on the class: an instance's ``delete()`` called through its class, or a refusal.

    ``Model.delete(instance)`` (as ``super()`` or a base class calls it) deletes the instance. A
    delete by id is the repository's, ``await client.model(Model).delete(id)``: the class has no
    form of its own, so that models can override ``delete()`` with a method of their own (a soft
    delete) that type checkers take.

    Raises:
        TypeError: The first argument is not an instance of the model (a client, a session or an id).
    """
    if args and isinstance(args[0], model):
        return _delete_instance(args[0], *args[1:], **options)
    name = model.__name__
    raise TypeError(
        f"{name}.delete() deletes an instance, and the class has no delete by id: "
        f"`await client.model({name}).delete(id)` deletes the document with the id (no hooks run), "
        f"`await instance.delete()` an instance that was read (its hooks run)"
    )


async def _delete_instance(instance: Any, /, *args: Any, **options: Any) -> Any:
    """``instance.delete([client])``: deletes this instance's document (``repository.delete``).

    Raises:
        TypeError: A positional argument is not a client or a session: the instance deletes
            itself, and takes no id.
    """
    client = None
    if args and (args[0] is None or isinstance(args[0], (Client, Session))):
        client, args = args[0], args[1:]
    if args:
        name = type(instance).__name__
        raise TypeError(
            f"{name}.delete() of an instance deletes that instance and takes no id: `await instance.delete()` (or "
            f"`await instance.delete(session)`), or `await client.model({name}).delete(id)` to delete another "
            "document by its id"
        )
    shard = set(options) - {"condition", "rules", "atomic", "returning", "max_cascade"}
    if shard:
        raise TypeError(f"delete() of an instance got unexpected keyword arguments: {', '.join(sorted(shard))}")
    return await _instance_repository(instance, client, "delete").delete(instance, **options)


class _DeleteMethod:
    """``delete`` of models at run time: ``instance.delete()``, and on the class a ``TypeError`` naming the right call.

    Type checkers see the method in :class:`_Persistence` instead, so that a model's own
    ``async def delete(self, ...)`` overrides it as any method.
    """

    __slots__ = ()

    def __get__(self, instance: Any, owner: Any = None, /) -> Any:
        if instance is None:
            return types.MethodType(_delete_on_the_class, owner)
        return types.MethodType(_delete_instance, instance)


class _Persistence:
    """The persistence methods of models, through ``client.model(Model)``.

    :class:`Model` and :class:`bsonic.PydanticModel` share them: ``Model.create(client, ...)``,
    ``Model.get(client, id)``, ``Model.get_or_raise(client, id)``, ``Model.find(client, ...)`` and
    ``Model.aggregate(client)`` on the class, and ``save()``, ``delete()``, ``update()``,
    ``refresh()``, ``increment()``, ``decrement()`` and ``add()`` on instances that a repository
    read or wrote. The other operations are the repository's
    (``client.model(Model)``). Repositories,
    queries and batches take the classes that derive from it.

    The client is optional: without one, the classmethods and ``instance.create()`` use the
    current client, the innermost :func:`bsonic.use` scope's, else the process-wide
    :func:`bsonic.set_default_client`, and raise ``TypeError`` before any I/O when there is none.
    A first positional argument is the client when it is a ``bsonic.Client`` or a
    ``bsonic.Session``; an id or a condition never is one. Instances no repository read or wrote
    (new ones, ``from_document()``, ``copy()``, unpickled ones) go through ``client.model(Model)``
    of the current client, which binds them, and raise ``RuntimeError`` before any I/O when
    there is none.
    """

    __slots__ = ()

    if TYPE_CHECKING:
        # `cls` is typed as the constructor, so type checkers check the field values of
        # `Model.create(client, ...)` and `Model.create(...)` like those of `Model(...)`. The last
        # two forms are `instance.create(client)` and `instance.create()`, which take no values.
        @overload
        @classmethod
        async def create[**P, M](
            cls: Callable[P, M], client: Client | Session, /, *args: P.args, **kwargs: P.kwargs
        ) -> M: ...
        @overload
        @classmethod
        async def create[**P, M](cls: Callable[P, M], /, *args: P.args, **kwargs: P.kwargs) -> M: ...
        @overload
        @classmethod
        async def create[M](cls: type[M], client: Client | Session, /) -> M: ...
        @overload
        @classmethod
        async def create[M](cls: type[M], /) -> M: ...
        @classmethod
        async def create(cls, /, *args: Any, **kwargs: Any) -> Any:
            """``Model.create([client], **values)`` or ``instance.create([client])``: inserts a new document."""
    else:
        create = _CreateMethod()

    @overload
    @classmethod
    async def get(cls, client: Client | Session, id: Any, /, **shard_key: Any) -> Self | None: ...
    @overload
    @classmethod
    async def get(cls, id: Any, /, **shard_key: Any) -> Self | None: ...
    @classmethod
    async def get(cls, /, *args: Any, **shard_key: Any) -> Self | None:
        """The document with this id, or ``None`` (``client.model(Model).get(id)``).

        The instance returned is bound to ``client.model(Model)``; given a session, it is read
        in the session (and its transaction) and bound to ``session.model(Model)``. A sharded model takes the
        values of its shard key fields as keywords, so that the read goes to one shard
        (``Order.get(client, order_id, customer_id=...)``).

        The client is optional: without it (``User.get(user_id)``), the current client is used
        (:func:`bsonic.use`, else :func:`bsonic.set_default_client`). The first of two positional
        arguments is the client; an id alone is never taken for one.

        Example::

            ada = await User.get(client, user_id)
            with bsonic.use(client):
                ada = await User.get(user_id)

        Raises:
            TypeError: Before any I/O: the client is not a ``bsonic.Client`` or a
                ``bsonic.Session``, no client is passed or set, or a keyword is not a field of
                the shard key.
        """
        if len(args) == 2:
            client = args[0]
            if isinstance(client, (Client, Session)):
                return await client.model(cls).get(args[1], **shard_key)
            raise _not_a_client(cls, "get", client)
        if len(args) == 1 and not isinstance(args[0], (Client, Session)):
            return await _default_model(cls, "get").get(args[0], **shard_key)
        usage = _USAGE["get"].format(name=cls.__name__)
        raise TypeError(f"{cls.__name__}.get() takes an id, after the client when one is passed: {usage}")

    @overload
    @classmethod
    async def get_or_raise(cls, client: Client | Session, id: Any, /, **shard_key: Any) -> Self: ...
    @overload
    @classmethod
    async def get_or_raise(cls, id: Any, /, **shard_key: Any) -> Self: ...
    @classmethod
    async def get_or_raise(cls, /, *args: Any, **shard_key: Any) -> Self:
        """The document with this id (``client.model(Model).get_or_raise(id)``); the client as in :meth:`get`.

        Example::

            ada = await User.get_or_raise(client, user_id)  # DocumentNotFoundError when missing

        Raises:
            DocumentNotFoundError: No document of the model has the id (it is in ``.id``).
            TypeError: Before any I/O: the client is not a ``bsonic.Client`` or a
                ``bsonic.Session``, no client is passed or set, or a keyword is not a field of
                the shard key.
        """
        if len(args) == 2:
            client = args[0]
            if isinstance(client, (Client, Session)):
                return await client.model(cls).get_or_raise(args[1], **shard_key)
            raise _not_a_client(cls, "get_or_raise", client)
        if len(args) == 1 and not isinstance(args[0], (Client, Session)):
            return await _default_model(cls, "get_or_raise").get_or_raise(args[0], **shard_key)
        usage = _USAGE["get_or_raise"].format(name=cls.__name__)
        raise TypeError(f"{cls.__name__}.get_or_raise() takes an id, after the client when one is passed: {usage}")

    @overload
    @classmethod
    def find(cls, client: Client | Session, /, *conditions: Condition | bool) -> Query[Self]: ...
    @overload
    @classmethod
    def find(cls, /, *conditions: Condition | bool) -> Query[Self]: ...
    @classmethod
    def find(cls, /, *conditions: Any) -> Query[Self]:
        """A query of the documents that meet every condition (``client.model(Model).find(...)``).

        The client is optional: without it (``User.find(User.age >= 18)``), the current client is
        used (:func:`bsonic.use`, else :func:`bsonic.set_default_client`) when ``find`` is called.

        Example::

            adults = await User.find(client, User.age >= 18).sort(User.name).all()
            with bsonic.use(client):
                adults = await User.find(User.age >= 18).sort(User.name).all()

        Raises:
            TypeError: The first argument is neither a client, a session nor a condition, no
                client is passed or set, or a condition uses a path of another model.
        """
        if conditions:
            first = conditions[0]
            if isinstance(first, (Client, Session)):
                return first.model(cls).find(*conditions[1:])
            if not isinstance(first, (Condition, bool)):
                raise _not_a_client(cls, "find", first)
        return _default_model(cls, "find").find(*conditions)

    @overload
    @classmethod
    async def find_one(cls, client: Client | Session, /, *conditions: Condition | bool) -> Self | None: ...
    @overload
    @classmethod
    async def find_one(cls, /, *conditions: Condition | bool) -> Self | None: ...
    @classmethod
    async def find_one(cls, /, *conditions: Any) -> Self | None:
        """The first document that meets every condition, or ``None``: ``Model.find(...).first()`` in one call.

        It reads through ``client.model(Model).find_one(...)``, so a repository of the model's own
        (``repository=``) whose ``find()`` hides documents (a soft delete) hides them here too.
        Without a sort, which document of several comes first is the server's choice: sort with
        ``Model.find(...).sort(...).first()``, or use ``Model.find(...).one()`` where a second one
        would be a bug.

        Example::

            ada = await User.find_one(client, User.email == "ada@example.com")
            with bsonic.use(client):
                ada = await User.find_one(User.email == "ada@example.com")

        Raises:
            TypeError: The first argument is neither a client, a session nor a condition, no
                client is passed or set, or a condition uses a path of another model; before any I/O.
        """
        if conditions:
            first = conditions[0]
            if isinstance(first, (Client, Session)):
                return await first.model(cls).find_one(*conditions[1:])
            if not isinstance(first, (Condition, bool)):
                raise _not_a_client(cls, "find_one", first)
        return await _default_model(cls, "find_one").find_one(*conditions)

    @overload
    @classmethod
    def aggregate(
        cls, client: Client | Session, /, pipeline: RawPipeline | None = None
    ) -> Aggregation[dict[str, Any]]: ...
    @overload
    @classmethod
    def aggregate(cls, pipeline: RawPipeline, /) -> Aggregation[dict[str, Any]]: ...
    @overload
    @classmethod
    def aggregate(cls, /, *, pipeline: RawPipeline | None = None) -> Aggregation[dict[str, Any]]: ...
    @classmethod
    def aggregate(cls, client: Any = MISSING, /, pipeline: RawPipeline | None = None) -> Aggregation[dict[str, Any]]:
        """An aggregation of the model's documents (``client.model(Model).aggregate(...)``); nothing is read yet.

        Given a session, it reads in the session and its transaction. The client is optional:
        without it (``User.aggregate()``, ``User.aggregate(bsonic.raw_pipeline([...]))``), the
        current client is used (:func:`bsonic.use`, else :func:`bsonic.set_default_client`) when
        ``aggregate`` is called.

        Example::

            top = await (
                User.aggregate(client)
                .group(User.address.city, users=bsonic.count())
                .into(CityStats)
                .sort(CityStats.users.desc())
                .all()
            )

        Raises:
            TypeError: The first argument is neither a client, a session nor a raw pipeline, or no
                client is passed or set.
        """
        if isinstance(client, (Client, Session)):
            return client.model(cls).aggregate(pipeline)
        if client is MISSING:
            return _default_model(cls, "aggregate").aggregate(pipeline)
        if isinstance(client, RawPipeline) and pipeline is None:
            return _default_model(cls, "aggregate").aggregate(client)
        raise _not_a_client(cls, "aggregate", client)

    @property
    def is_loaded(self) -> bool:
        """Whether a repository read or wrote this instance (``save()`` then writes its changes)."""
        raw = _get(self, "_bsonic_raw")
        return raw is not MISSING and raw is not None

    async def save(
        self, client: Client | Session | None = None, /, *, condition: Condition | bool | None = None
    ) -> Self:
        """Writes what changed since the instance was read (``repository.save``).

        Given a client or a session (``await order.save(session)``), it writes through
        ``client.model(Model)``: in the session and its transaction, and the instance stays bound
        to it, as ``session.model(Model).save(order)`` does. Without one, it writes through the
        repository that last read or wrote the instance (its session until that ended). An instance
        no repository read or wrote goes through ``client.model(Model)`` of the current client
        (:func:`bsonic.use`, else :func:`bsonic.set_default_client`), which creates and binds it;
        the other instance methods do the same, by id.

        Raises:
            TypeError: ``client`` is not a ``bsonic.Client`` or a ``bsonic.Session``.
            RuntimeError: No client is passed, no repository read or wrote the instance, and no
                client is set.
        """
        return await _instance_repository(self, client, "save").save(self, condition=condition)

    async def put(self, client: Client | Session | None = None, /) -> Self:
        """Writes the instance whole: creates its document, or replaces the one with its id (``repository.put``).

        Takes a client or a session first as ``save()`` does (``await order.put(session)``).

        Raises:
            TypeError: ``client`` is not a ``bsonic.Client`` or a ``bsonic.Session``.
            RuntimeError: No client is passed, no repository read or wrote the instance, and no
                client is set.
            UniqueConstraintError: Another document has the value of a unique field.
        """
        return await _instance_repository(self, client, "put").put(self)

    if TYPE_CHECKING:

        @overload
        async def delete(
            self,
            client: Client | Session | None = None,
            /,
            *,
            condition: Condition | bool | None = None,
            rules: bool = True,
            atomic: bool = True,
            returning: Literal[True] = True,
            max_cascade: int | None = MAX_CASCADE,
        ) -> Self | None: ...
        @overload
        async def delete(
            self,
            client: Client | Session | None = None,
            /,
            *,
            condition: Condition | bool | None = None,
            rules: bool = True,
            atomic: bool = True,
            returning: Literal[False],
            max_cascade: int | None = MAX_CASCADE,
        ) -> bool: ...
        async def delete(
            self,
            client: Client | Session | None = None,
            /,
            *,
            condition: Condition | bool | None = None,
            rules: bool = True,
            atomic: bool = True,
            returning: bool = True,
            max_cascade: int | None = MAX_CASCADE,
        ) -> Self | bool | None:
            """Deletes the document (``repository.delete``) and returns it as it was, or ``None``.

            The delete rules of the references to it (``field(on_delete=...)``) apply with it, in a
            transaction: ``rules=False`` deletes it without them, ``atomic=False`` applies them
            without a transaction (a standalone server), and ``max_cascade`` bounds how many
            documents their cascades delete (10,000 by default; ``None`` for no bound).
            ``returning=False`` sends ``deleteOne``, which costs less, and returns whether it
            deleted the document. A delete by id is the repository's:
            ``await client.model(Model).delete(id)``. Given a client or a session first
            (``await order.delete(session)``), it deletes through ``client.model(Model)``, in the
            session and its transaction.

            A model's own ``delete()`` that overrides this one keeps the client first, and adds
            what it takes after the ``*``: ``async def delete(self, client=None, /, *, soft=False,
            **options: Any) -> Any``. It passes ``returning=`` to ``super().delete()`` explicitly,
            one call for each value (``if options.pop("returning", True): return await
            super().delete(client, returning=True, **options)``), so that pyright picks an
            overload: its strict mode refuses the unknown result of ``super().delete(client,
            **options)`` (``bsonic guide usage#5-reading``).

            Raises:
                RuntimeError: No repository read or wrote the instance, and no client is set.
                ReferencedError: A reference to it says ``on_delete="deny"``, or its cascades would
                    delete more than ``max_cascade`` documents (nothing is deleted).
            """
    else:
        delete = _DeleteMethod()

    @overload
    async def update(
        self,
        client: Client | Session | None,
        /,
        *actions: UpdateAction | RawPipeline,
        condition: Condition | bool | None = None,
        upsert: bool = False,
        returning: Literal[True] = True,
    ) -> Self: ...
    @overload
    async def update(
        self,
        client: Client | Session | None,
        /,
        *actions: UpdateAction | RawPipeline,
        condition: Condition | bool | None = None,
        upsert: bool = False,
        returning: Literal[False],
    ) -> None: ...
    @overload
    async def update(
        self,
        *actions: UpdateAction | RawPipeline,
        condition: Condition | bool | None = None,
        upsert: bool = False,
        returning: Literal[True] = True,
    ) -> Self: ...
    @overload
    async def update(
        self,
        *actions: UpdateAction | RawPipeline,
        condition: Condition | bool | None = None,
        upsert: bool = False,
        returning: Literal[False],
    ) -> None: ...
    async def update(
        self,
        *actions: Client | Session | UpdateAction | RawPipeline | None,
        condition: Condition | bool | None = None,
        upsert: bool = False,
        returning: bool = True,
    ) -> Self | None:
        """Applies update actions atomically and refreshes the instance with the result (``repository.update``).

        ``returning=False`` sends ``updateOne``, which costs the server less, and returns ``None``:
        the instance is left as it was then (``refresh()`` it before saving it).

        Example::

            await user.update(User.visits.increment(), User.tags.append(["vip"]))
            await user.update(User.visits.increment(), returning=False)  # nothing read back

        When every action sets or removes a field, the model's ``@bsonic.validator`` methods run
        first, on the instance with those values applied, as before ``save()``. A client or a
        session first (``await order.update(session, Order.qty.set(2))``) writes through
        ``client.model(Model)``, as ``save()`` does; ``None`` first is no client, as with the other
        instance writes, so that an optional session can be passed along.

        Raises:
            TypeError: Before any I/O: an action is neither an update action nor a
                ``raw_pipeline()``, such as a client or a session after the first position.
            RuntimeError: No client is passed, no repository read or wrote the instance, and no
                client is set.
            ValidationError: A rule across fields refused the instance as the update would leave
                it (nothing is sent), or a guard failed.
        """
        client: object = None
        if actions and (actions[0] is None or isinstance(actions[0], (Client, Session))):
            client, actions = actions[0], actions[1:]
        repository = _instance_repository(self, client, "update")
        updates = _actions_of(self, actions)
        if returning:
            return await repository.update(self, *updates, condition=condition, upsert=upsert)
        return await repository.update(self, *updates, condition=condition, upsert=upsert, returning=False)

    async def refresh(self, client: Client | Session | None = None, /) -> Self:
        """Reads the document again, in place, from the primary (``repository.refresh``).

        Given a client or a session first (``await order.refresh(session)``), it reads through
        ``client.model(Model)``: in the session and its transaction, which then holds the instance.

        Raises:
            TypeError: ``client`` is not a ``bsonic.Client`` or a ``bsonic.Session``.
            RuntimeError: No client is passed, no repository read or wrote the instance, and no
                client is set.
            DocumentNotFoundError: The document is gone.
        """
        return await _instance_repository(self, client, "refresh").refresh(self)

    @overload
    async def increment(self, path: _Value[int], amount: int = 1, /, *, condition: _Condition = None) -> Self: ...
    @overload
    async def increment(self, path: _Value[float], amount: float = 1, /, *, condition: _Condition = None) -> Self: ...
    @overload
    async def increment(
        self, path: _Value[Decimal], amount: Decimal | int = 1, /, *, condition: _Condition = None
    ) -> Self: ...
    @overload
    async def increment(
        self, path: _Value[timedelta], amount: timedelta, /, *, condition: _Condition = None
    ) -> Self: ...
    async def increment(self, path: Any, amount: Any = 1, /, *, condition: _Condition = None) -> Self:
        """Adds ``amount`` (default 1) to a number atomically: ``update(path.increment(amount))``.

        Example::

            await page.increment(Page.views)

        Raises:
            RuntimeError: No repository read or wrote the instance, and no client is set.
        """
        repository = _repository_of(self, "increment")
        return await repository.update(self, _path_of(self, path, "increment").increment(amount), condition=condition)

    @overload
    async def decrement(self, path: _Value[int], amount: int = 1, /, *, condition: _Condition = None) -> Self: ...
    @overload
    async def decrement(self, path: _Value[float], amount: float = 1, /, *, condition: _Condition = None) -> Self: ...
    @overload
    async def decrement(
        self, path: _Value[Decimal], amount: Decimal | int = 1, /, *, condition: _Condition = None
    ) -> Self: ...
    @overload
    async def decrement(
        self, path: _Value[timedelta], amount: timedelta, /, *, condition: _Condition = None
    ) -> Self: ...
    async def decrement(self, path: Any, amount: Any = 1, /, *, condition: _Condition = None) -> Self:
        """Subtracts ``amount`` (default 1) from a number atomically: ``update(path.decrement(amount))``.

        A bound (``ge=0``) is checked by a guard: a decrement that would cross it raises
        ``ValidationError`` and changes nothing.

        Raises:
            RuntimeError: No repository read or wrote the instance, and no client is set.
        """
        repository = _repository_of(self, "decrement")
        return await repository.update(self, _path_of(self, path, "decrement").decrement(amount), condition=condition)

    @overload
    async def add[E](self, path: _Set[E], value: E | AbstractSet[E], /, *, condition: _Condition = None) -> Self: ...
    @overload
    async def add[E](self, path: _Sequence[E], value: E, /, *, condition: _Condition = None) -> Self: ...
    @overload
    async def add(self, path: _Value[int], value: int, /, *, condition: _Condition = None) -> Self: ...
    @overload
    async def add(self, path: _Value[float], value: float, /, *, condition: _Condition = None) -> Self: ...
    @overload
    async def add(self, path: _Value[Decimal], value: Decimal | int, /, *, condition: _Condition = None) -> Self: ...
    @overload
    async def add(self, path: _Value[timedelta], value: timedelta, /, *, condition: _Condition = None) -> Self: ...
    async def add(self, path: Any, value: Any, /, *, condition: _Condition = None) -> Self:
        """Adds ``value`` atomically: an element to a set, an element at the end of a list, or to a number.

        Example::

            await user.add(User.roles, "admin")  # $addToSet
            await user.add(User.history, "login")  # $push
            await account.add(Account.balance, Decimal("2.50"))  # $inc

        Raises:
            TypeError: ``path`` holds neither numbers, sets nor lists.
            RuntimeError: No repository read or wrote the instance, and no client is set.
        """
        repository = _repository_of(self, "add")
        target = _path_of(self, path, "add")
        base = _unwrap(target._type())
        form = base.form if base is not None else "any"
        if form in ("set", "frozenset"):
            elements = value if isinstance(value, (set, frozenset)) else {value}
            action = target.add(elements)
        elif form in ("list", "tuple"):
            action = target.append([value])
        else:
            action = target.add(value)
        return await repository.update(self, action, condition=condition)


class Model(Document, _Persistence, abstract=True):
    """A model: documents of one collection, typed.

    Declare the collection with class keywords, and the fields with ``Attr[T]`` annotations. Every
    model has an id, stored as ``_id``: the field ``id``, a new :class:`bsonic.ObjectId` for each
    new instance, unless the model redeclares it (``id: Attr[str] = bsonic.id_field()``) or
    declares another field the id (``sku: Attr[str] = bsonic.id_field()``), which leaves the model
    no field ``id``.

    Class keywords:
        collection: The logical collection name (the client maps it to a physical one).
        database: A logical database name, when not the client's default.
        abstract: A base class with shared fields and no collection of its own.
        entity: The entity name of a polymorphic model's subclass, stored in ``type_attribute``.
        type_attribute: The stored name of the entity (``"_type"`` by default), declared where the
            collection is.
        undeclared: ``"keep"`` (the default) keeps the keys that no field declares and writes them
            back; ``"forbid"`` makes reading a document with one raise ``DocumentDecodeError``.
        on_decode_error: What the reads of queries (``first()`` and ``one()`` too) do with a
            document that does not fit: ``"raise"`` (the default)
            :class:`~bsonic.DocumentDecodeError`, ``"skip"`` it (with a ``document.skipped``
            event), or call a function with the error, which returns an instance in its place or
            ``None``. ``get()`` and ``refresh()`` always raise.
        validate_reads: ``True`` validates each document read as constructing it would (field
            constraints and validators, model validators, embedded documents too); one that
            fails is a :class:`~bsonic.DocumentDecodeError`. For collections that other writers
            fill: reads skip that work by default, since bsonic validated what it wrote and
            decoding checks every type exactly.
        change_stream_images: ``True`` makes the collection keep the documents before and after
            each change for change streams (``full_document="when_available"`` or
            ``"required"``, ``full_document_before_change=``): ``client.ensure_indexes()`` turns
            them on (``changeStreamPreAndPostImages``). Declared where the collection is.
        repository: A subclass of :class:`~bsonic.Repository` that ``client.model(Model)``,
            ``session.model(Model)`` and the model's classmethods (``Model.find()``,
            ``Model.get()``, ``Model.create()``, ...) build instead of ``Repository``, and that
            subclasses of the model inherit unless they give their own. A model's repository is
            made as ``MyRepository(client, Model)``. Static type checkers keep inferring
            ``Repository[Model]`` for ``client.model(Model)``.
        store_none: ``False`` leaves a ``None`` out of the stored document: the key of an
            optional field that is ``None`` is not written (``save()`` and ``update()`` remove
            it), and reads give ``None`` for a missing key as before. ``True`` (the default)
            stores ``None`` as a null. Subclasses inherit it, and ``field(store_none=True)``
            overrides it for one field. A field with a default other than ``None`` is refused
            under ``store_none=False`` (reading would give the default for the missing key), and
            embedded documents declare their own.
        view_on: The model whose collection this model's collection is a view of: MongoDB keeps
            no documents of its own for it, and answers its reads by running ``pipeline`` over the
            source's documents. ``client.ensure_indexes()`` creates the view (and changes its
            pipeline with ``modify=True``); its documents are read like any model's, and writes are
            refused before any request (MongoDB keeps views read-only). Declared with
            ``collection=`` (the view's name), in the source's database.
        pipeline: The view's pipeline: a function that takes the source model's aggregation
            (``client.model(Source).aggregate()``) and returns the view's, built with
            :class:`~bsonic.Aggregation`'s stages (``pipeline=lambda products:
            products.match(Product.active == True)``), or a :func:`~bsonic.raw_pipeline`. Without
            it, the view shows the source's documents as stored.
        timeseries: A :class:`~bsonic.TimeSeries`: the collection is a time series collection,
            which ``client.ensure_indexes()`` creates with its time and meta fields, granularity
            and expiry. MongoDB keeps its documents mostly as written: the repository refuses
            before any request what MongoDB refuses on one (``put()``, a ``save()`` or ``update()``
            of a stored document, ``find_one_and_*()``, an ``update_many()`` of other fields than
            the meta field, most writes in a transaction). Declared where the collection is.

    Instances that a repository read or wrote are bound to it and write themselves through it:
    ``save()``, ``update()``, ``increment()``, ``add()``, ``refresh()`` and ``delete()`` call
    ``client.model(Model)``'s methods. ``Model.get(client, id)``, ``Model.find(client, ...)`` and
    ``Model.create(client, **values)`` take the client first.

    Example::

        class User(bsonic.Model, collection="users"):
            email: Attr[str] = field(unique=True, validators=(str.lower,))
            name: Attr[str] = field(min_length=1)
            age: Attr[int | None] = field(default=None, ge=0)
            created_at: Attr[datetime] = bsonic.created_at()
            version: Attr[str] = bsonic.version()
    """

    __slots__ = ()
    __bsonic_library__ = True
    __bsonic_model__ = True

    if TYPE_CHECKING:
        # Type checkers see `Any`, so that a model can redeclare the id with a type of its own
        # (`id: Attr[str] = bsonic.id_field()`): pyright, mypy and pyrefly all accept that
        # override of no other declaration. A model that wants its ObjectId typed redeclares it
        # as `id: Attr[bsonic.ObjectId] = bsonic.id_field(default_factory=bsonic.ObjectId)`.
        id: Attr[Any] = id_field(default_factory=ObjectId)
    else:
        id: Attr[ObjectId] = id_field(default_factory=ObjectId)

    if TYPE_CHECKING:

        def __init_subclass__(
            cls,
            *,
            collection: str | None = None,
            database: str | None = None,
            abstract: bool = False,
            entity: str | None = None,
            type_attribute: str | None = None,
            undeclared: Literal["keep", "forbid"] = ...,
            on_decode_error: DecodeErrorPolicy | None = None,
            validate_reads: bool = ...,
            change_stream_images: bool = ...,
            repository: type[Repository[Any]] | None = None,
            store_none: bool = ...,
            view_on: type[_Persistence] | None = None,
            pipeline: RawPipeline | Callable[[Aggregation[dict[str, Any]]], Aggregation[Any]] | None = None,
            timeseries: TimeSeries | None = None,
        ) -> None:
            """The class keywords (see the class's documentation)."""


_DEFAULT_ID = type.__getattribute__(Model, "__bsonic_infos__")["id"]
