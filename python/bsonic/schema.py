"""``bsonic.schema_of(Model)``: what a model class declares, as plain data for tools (ADR 0043).

A :class:`ModelSchema` is a frozen description of a ``bsonic.Model``, a ``bsonic.Document``, a
``bsonic.PydanticModel`` or a plain pydantic model that one embeds: the collection and database,
the id, every field with its stored name, type, default, constraints and options, the stored
properties, the indexes and the shard key, and for polymorphic models the entities. It is a view:
no I/O, nothing it holds can change a model, and a class's own private structures (plans, checks)
are not in it. Tools that work on any model use it: admin pages, serializers, documentation
generators, migration scripts, and API layers that decide what a client may sort by.

It is built when :func:`schema_of` is called (a class's declaration is read once; indexes and the
entities of a collection are looked up again, as classes are created), so keep the result when you
call it often.
"""

from __future__ import annotations

import builtins  # noqa: TC003 - typing.get_type_hints() reads it (#533)
import contextlib
import copy
import typing
from collections.abc import Callable, Mapping  # noqa: TC003 - typing.get_type_hints() reads it (#533)
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Literal

from bsonic._schema import COPY, DEFAULT, FACTORY, FACTORY_VALUES, REQUIRED, FieldSpec, TypeSpec
from bsonic._schema import schema_of as _schema_of
from bsonic.attributes import OnDeleteRule, Role  # noqa: TC001 - typing.get_type_hints() reads it (#533)
from bsonic.codecs import Codec  # noqa: TC001 - typing.get_type_hints() reads it (#533)
from bsonic.expressions import Path  # noqa: TC001 - typing.get_type_hints() reads it (#533)
from bsonic.indexes import TimeSeries  # noqa: TC001 - typing.get_type_hints() reads it (#533)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from bsonic.indexes import DeclaredIndex

__all__ = [
    "FieldSchema",
    "IndexSchema",
    "ModelSchema",
    "RefPaths",
    "ShardKeySchema",
    "TypeSchema",
    "ref_paths",
    "schema_of",
]

#: What a type is: the kind of a plain field, a container (and its elements), an embedded document,
#: a union (and its members), an enum or a literal, a reference, or a type a codec stores.
type TypeKind = Literal[
    "any",
    "str",
    "int",
    "float",
    "decimal",
    "bool",
    "bytes",
    "binary",
    "datetime",
    "date",
    "timedelta",
    "uuid",
    "objectid",
    "enum",
    "literal",
    "list",
    "tuple",
    "set",
    "frozenset",
    "dict",
    "document",
    "union",
    "tagged",
    "ref",
    "refs",
    "codec",
]

_KINDS: Final = frozenset(typing.get_args(TypeKind.__value__))
_CONTAINERS: Final = frozenset({"list", "tuple", "set", "frozenset", "dict"})


@dataclass(frozen=True, slots=True, eq=False)
class TypeSchema:
    """The type of a field: how its values are stored, and what it is made of.

    ``Attr[int | None]`` is the kind ``"int"`` with ``nullable=True``; ``list[str]`` is the kind
    ``"list"`` with an ``element`` of the kind ``"str"``.

    Attributes:
        kind: What the type is (see :data:`TypeKind`).
        name: How messages name it (``"list[str]"``, ``"Address | None"``).
        nullable: Whether ``None`` is a value (``X | None``).
        bson: The BSON types its values are stored as (``"string"``, ``"int"``, ``"long"``, ``"array"``,
            ``"object"``, ``"binData"``, ..., ``"null"``), sorted; all of them for ``Any`` and
            for most codecs.
        element: The type of the elements of a list, tuple, set or frozenset, or of a dict's values.
        members: The members of a union (a union of types stored differently), in order.
        classes: The embedded document classes of a ``"document"`` (one) or of a ``"tagged"`` union
            of documents (its members, told apart by ``discriminator``).
        discriminator: For ``"tagged"``: the stored key whose value tells the classes apart.
        model: For ``"ref"``: the model that the reference points to.
        models: For ``"refs"`` (a reference to one of several models, ``Ref[Post] | Ref[Photo]``):
            each model, by the name its references store (``{"Post": Post, "Photo": Photo}``).
        enum: For ``"enum"``: the enum class.
        values: For ``"enum"`` and ``"literal"``: the stored values, in order.
        codec: For ``"codec"``: the :class:`~bsonic.Codec` that stores the values (``None`` when
            pydantic's own JSON form does, for a type that bsonic stores as pydantic dumps it).
    """

    kind: TypeKind
    name: str
    nullable: bool = False
    bson: tuple[str, ...] = ()
    element: TypeSchema | None = None
    members: tuple[TypeSchema, ...] = ()
    classes: tuple[type, ...] = ()
    discriminator: str | None = None
    model: type | None = None
    models: Mapping[str, type] | None = None
    enum: type | None = None
    values: tuple[Any, ...] = ()
    codec: Codec[Any] | None = None

    def __repr__(self) -> str:
        return f"TypeSchema({self.name})"


@dataclass(frozen=True, slots=True, eq=False)
class FieldSchema:
    """A field of a model or an embedded document, or a stored property.

    Attributes:
        name: The Python name.
        stored_name: The key it is stored under (``"_id"`` for the id).
        type: Its type.
        declared_in: The class whose body declares it (a base's, for an inherited field).
        required: Whether the constructor needs a value (no default, and ``init`` is true).
        init: Whether the constructor takes it (``False`` for the automatic fields, the version
            and stored properties).
        has_default: Whether it has a default or a default factory.
        default: The default (checked, as the field stores it), or ``None`` without one.
        default_factory: The callable that makes the default, or ``None``.
        factory_takes_values: Whether it takes a dict of the values of the fields before this one.
        role: ``"id"``, ``"created_at"``, ``"updated_at"``, ``"version"``, ``"ttl"``,
            ``"computed"`` (a stored property) or ``None``.
        min_length: The least length (of a ``Binary``: its data).
        max_length: The greatest length.
        pattern: The regular expression that strings must match as a whole.
        ge: Values must be greater than or equal to this (also ``gt``, ``le``, ``lt``).
        gt: Values must be greater than this.
        le: Values must be less than or equal to this.
        lt: Values must be less than this.
        subtype: The binary subtypes a ``Binary`` field accepts (``None``: any).
        validators: The callables that check (and may normalize) its values.
        unique: A unique index on the field (``field(unique=True)``).
        index: An index on the field (``field(index=True)``).
        immutable: The value cannot change once stored.
        secret: The value is kept out of reprs.
        repr: Whether ``repr()`` of an instance shows it.
        read_names: Keys it was stored under before a rename.
        discriminator: The stored key that tells the documents of a union apart, when declared
            (``None`` when a function does: pydantic's ``Discriminator(function)``).
        chosen_by: For a union of documents whose member another field of the document chooses
            (``field(chosen_by=...)``): that field's name and the member of each of its values.
        on_delete: What a delete of a referenced document does to this field's documents (``"ignore"``
            unless declared).
        on_delete_hooks: The delete rule runs the hooks of the documents it deletes or changes
            (``field(on_delete=..., hooks=True)``).
        owns_files: The GridFS bucket (its logical name) of the files whose ids the field holds,
            which a delete of the document deletes (``field(owns_files=...)``); ``None`` otherwise.
        store_none: ``False`` when a ``None`` leaves the key out of the stored document (``store_none=False``
            of the field or its class; only a field that can be ``None`` does).
        description: Its documentation.
        reference: For a field that holds references (``Ref[Author]``, optional or in a list, set or
            dict): the model they point to; otherwise ``None``.
    """

    name: str
    stored_name: str
    type: TypeSchema
    declared_in: builtins.type
    required: bool = False
    init: bool = True
    has_default: bool = False
    default: Any = None
    default_factory: Callable[..., Any] | None = None
    factory_takes_values: bool = False
    role: Role | None = None
    min_length: int | None = None
    max_length: int | None = None
    pattern: str | None = None
    ge: Any = None
    gt: Any = None
    le: Any = None
    lt: Any = None
    subtype: tuple[int, ...] | None = None
    validators: tuple[Callable[[Any], Any], ...] = ()
    unique: bool = False
    index: bool = False
    immutable: bool = False
    secret: bool = False
    repr: bool = True
    read_names: tuple[str, ...] = ()
    discriminator: str | None = None
    chosen_by: tuple[str, Mapping[Any, builtins.type]] | None = None
    on_delete: OnDeleteRule = "ignore"
    on_delete_hooks: bool = False
    owns_files: str | None = None
    store_none: bool = True
    description: str | None = None
    reference: builtins.type | None = None

    def __repr__(self) -> str:
        return _field_line(self)


@dataclass(frozen=True, slots=True, eq=False)
class IndexSchema:
    """An index of a model's collection, as ``client.ensure_indexes()`` creates it.

    Attributes:
        name: The index's name.
        keys: The stored paths and their kinds, in order: ``1``, ``-1`` or ``"hashed"``.
        fields: The Python paths of the keys, as declared (``"address.city"``).
        unique: A unique index.
        expire_after: The TTL in seconds (``None``: not a TTL index).
        partial_filter: The partial filter, with stored names.
        collation: The collation.
        hidden: Hidden from the query planner.
        declared_by: Where it is declared (``"Member.number_per_org"``, ``"Member.email"``).
        model: The class whose documents it covers (a subclass's indexes cover its entities only).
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
    model: type | None = None

    def __repr__(self) -> str:
        keys = ", ".join(f"{key}{'' if kind == 1 else f' {kind}'}" for key, kind in self.keys)
        flags = [text for text, on in (("unique", self.unique), ("hidden", self.hidden)) if on]
        if self.expire_after is not None:
            flags.append(f"ttl {self.expire_after}s")
        if self.partial_filter:
            flags.append("partial")
        if self.collation:
            flags.append("collation")
        return f"{self.name}: ({keys}){''.join(f' {flag}' for flag in flags)}  <- {self.declared_by}"


@dataclass(frozen=True, slots=True, eq=False)
class ShardKeySchema:
    """The shard key of a sharded model's collection.

    Attributes:
        keys: The stored paths and their kind (``1`` ranged, or ``"hashed"``).
        fields: The Python names (paths) that were declared.
    """

    keys: tuple[tuple[str, int | str], ...]
    fields: tuple[str, ...]

    def __repr__(self) -> str:
        return "ShardKeySchema(" + ", ".join(f"{key}{'' if kind == 1 else f' {kind}'}" for key, kind in self.keys) + ")"


@dataclass(frozen=True, slots=True, eq=False)
class ModelSchema:
    """What a model class declares.

    Attributes:
        model: The model or document class.
        kind: ``"model"`` (``bsonic.Model``, ``bsonic.PydanticModel``: documents with an id of
            their own in a collection) or ``"document"`` (embedded in documents).
        pydantic: Whether it is a pydantic model.
        abstract: Declares fields for subclasses; no instances, no collection of its own.
        collection: The collection name (``None`` for documents and abstract models).
        database: The database name, when the model names one (else the client's default).
        id: The id field's Python name (``None`` for documents).
        fields: The fields by Python name, in declaration order (a model's id first).
        properties: The stored properties (``@bsonic.stored``) by Python name: computed on every
            write and stored, not assigned by reads.
        indexes: The indexes of the model's collection (of its class and every subclass, as
            ``ensure_indexes()`` creates them); empty for documents and abstract models.
        shard_key: The collection's shard key, or ``None``.
        entity: This class's name in the type attribute of a polymorphic collection (``entity=``).
        type_attribute: The stored key that holds the entity name (``None`` unless the collection is
            polymorphic).
        entities: For a polymorphic collection: its entity classes by name.
        undeclared: ``"keep"`` or ``"forbid"`` keys in stored documents that no field declares.
        store_none: ``False`` when the class leaves a ``None`` out of the stored document (the class keyword).
        validate_reads: Whether reads validate documents as constructing them would.
        on_decode_error: What queries do with a stored document that does not fit.
        change_stream_images: Whether the collection keeps pre- and post-images.
        repository: The :class:`~bsonic.Repository` subclass the model declares (``None``: ``Repository``).
        view_on: The model whose collection the model's collection is a view of (``view_on=``), or
            ``None``. Its pipeline is built for a client (``ensure_indexes()``), not shown here.
        timeseries: The time series collection the model's collection is (``timeseries=``), or ``None``.
    """

    model: type
    kind: Literal["model", "document"]
    pydantic: bool
    abstract: bool
    collection: str | None
    database: str | None
    id: str | None
    fields: Mapping[str, FieldSchema]
    properties: Mapping[str, FieldSchema] = field(default_factory=lambda: MappingProxyType({}))
    indexes: tuple[IndexSchema, ...] = ()
    shard_key: ShardKeySchema | None = None
    entity: str | None = None
    type_attribute: str | None = None
    entities: Mapping[str, type] = field(default_factory=lambda: MappingProxyType({}))
    undeclared: Literal["keep", "forbid"] = "keep"
    store_none: bool = True
    validate_reads: bool = False
    on_decode_error: Any = None
    change_stream_images: bool = False
    repository: type | None = None
    view_on: type | None = None
    timeseries: TimeSeries | None = None

    def by_stored_name(self, key: str) -> FieldSchema | None:
        """The field or stored property that is stored under ``key``, or ``None``."""
        for each in (*self.fields.values(), *self.properties.values()):
            if each.stored_name == key:
                return each
        return None

    def __repr__(self) -> str:
        return _model_text(self)


def schema_of(model: type) -> ModelSchema:
    """What a model class declares: its fields, how they are stored, indexes, shard key and polymorphism.

    Works the same for ``bsonic.Model``, ``bsonic.Document``, ``bsonic.PydanticModel`` and the plain
    pydantic models that models embed. A read-only view: no I/O, nothing in it changes the class.

    Example::

        schema = bsonic.schema_of(Account)
        schema.collection  # "accounts"
        schema.fields["email"].unique  # True
        [(field.name, field.type.name) for field in schema.fields.values()]
        print(schema)  # a table of the fields, the indexes and the rest

    Args:
        model: A model or document class (not an instance).

    Returns:
        The description.

    Raises:
        TypeError: ``cls`` is not a bsonic model or document, or its fields break bsonic's rules.
        NameError: An annotation names a class that does not exist (yet).
    """
    if not isinstance(model, type):
        raise TypeError(f"schema_of() takes a model class, got {type(model).__name__}: use type(instance)")
    return _describe(model)


class RefPaths(typing.NamedTuple):
    """The paths of references that :func:`ref_paths` finds: what ``fetch()`` takes to load them all.

    Attributes:
        paths: The model's own paths of references, for the paths of ``fetch()``.
        through: The paths of references of the models they refer to, level by level, for its
            ``through=``.
    """

    paths: tuple[Path[Any], ...]
    through: tuple[Path[Any], ...]


def ref_paths(model: type, /, *, depth: int | None = None) -> RefPaths:
    """Every path of references of a model, and of the models it refers to, as ``fetch()`` takes them.

    For an application that moves from an ODM that loaded every reference with each read: the
    first step of the port fetches them all, and each read then moves to a ``fetch()`` of the paths
    it uses, which reads less::

        refs = bsonic.ref_paths(Order)  # (Order.customer, ...), through=(Customer.region, ...)
        orders = await Order.find(client).fetch(*refs.paths, through=refs.through).all()

    The paths are the fields of references the model declares (one, optional, a union of models,
    lists, tuples and sets of them), and those inside embedded documents, unions of them and lists of
    them (``Post.comments.author``), in the order of the fields; ``through`` has those of the models they
    refer to, then of the models those refer to, and so on. A path of ``through`` that would lead
    back to a model whose paths a level before it reads (``Region.parent``; ``Order.customer`` once
    ``Customer.last_order`` loads orders) is left out, where ``fetch()`` would refuse the levels as
    going on without end: the documents it refers to are not loaded at that level
    (:func:`bsonic.fetch_refs` loads them from the instances). ``depth`` limits the levels that
    ``fetch()`` loads: 1 for the model's own paths alone, 2 with the paths of the models they refer
    to, ``None`` (the default) for all. ``fetch()`` reads a path of ``through`` in the documents of
    its model at every level that loads them, so a path whose model a deeper level loads too is
    left out where it would read past ``depth`` there.
    A model without references gives no paths, which ``fetch()`` does not take: test
    ``refs.paths`` first.

    Raises:
        TypeError: ``model`` is not a model class (a :class:`bsonic.Model` or a
            ``bsonic.PydanticModel``), or ``depth`` is not an int.
        ValueError: ``depth`` is below 1.
    """
    from bsonic import _joins

    try:
        options = type.__getattribute__(model, "__bsonic_options__")
    except (AttributeError, TypeError):
        options = None
    if options is None or not options.is_model:
        raise TypeError(f"ref_paths() takes a model class, got {model!r}")
    if depth is not None and (type(depth) is not int or isinstance(depth, bool)):
        raise TypeError(f"ref_paths(): depth= is an int (1 or more) or None, got {type(depth).__name__}")
    if depth is not None and depth < 1:
        raise ValueError(f"ref_paths(): depth= is 1 (the model's own paths) or more, or None for all, got {depth}")
    first = _references_of(model)
    found: list[_joins.Reference] = []
    level = [target for reference in first for target in reference.targets]
    visited: set[type] = set()
    remaining = None if depth is None else depth - 1
    while level and (remaining is None or remaining > 0):
        next_level: list[type] = []
        for target in dict.fromkeys(level):
            if target in visited:
                continue
            visited.add(target)
            for candidate in _references_of(target):
                if any(known.key == candidate.key and known.model is candidate.model for known in found):
                    continue
                try:
                    _joins._check_cycles([*found, candidate])
                except TypeError:
                    continue  # it leads back to a model of a level before it
                if depth is not None and not _within(first, [*found, candidate], depth):
                    continue  # fetch() would read through it at a deeper level too (its model loads at several)
                found.append(candidate)
                next_level.extend(candidate.targets)
        level = next_level
        if remaining is not None:
            remaining -= 1
    return RefPaths(tuple(reference.path for reference in first), tuple(reference.path for reference in found))


def _within(first: Sequence[Any], through: Sequence[Any], depth: int) -> bool:
    """Whether ``fetch()`` of ``first`` with ``through`` loads ``depth`` levels at most.

    ``fetch()`` reads each path of ``through`` in every document of its model that a level loads,
    so a model loaded at two levels reads its paths at both: the deepest chain counts.
    """
    from bsonic import _joins

    pending = [(target, 1) for reference in first for target in reference.targets]
    while pending:
        model, level = pending.pop()
        for reference in through:
            if _joins._related(model, reference.model):
                if level >= depth:
                    return False
                pending.extend((target, level + 1) for target in reference.targets)
    return True


def _references_of(model: type) -> list[Any]:
    """The paths of references of the fields ``model`` declares, at any depth of embedded documents."""
    from bsonic import _joins

    found: list[Any] = []

    def walk(path: Path[Any], spec: TypeSpec, seen: frozenset[type]) -> None:
        while spec.form == "optional" or spec.form in ("list", "tuple", "set", "frozenset"):
            inner = spec.inner if spec.form == "optional" else spec.element
            if inner is None:
                return
            spec = inner
        if spec.form in ("ref", "refs"):
            with contextlib.suppress(TypeError):  # a path that fetch() does not take
                found.append(_joins.reference(model, path, "fetch"))
        elif spec.form == "document" and len(spec.documents) == 1:
            (document,) = spec.documents
            if document in seen:
                return  # a document that holds its own class (a tree): its levels are the data's
            for name, inner in _schema_of(document).fields.items():
                walk(path._attribute(name), inner.type, seen | {document})  # (set, size: fields, not methods)
        elif spec.form in ("document", "tagged", "union"):  # a union of documents: each name once
            # (A member that holds this union is a tree, as above: its levels are the data's.)
            members = [document for document in spec.documents if document not in seen]
            for name in dict.fromkeys(name for document in members for name in _schema_of(document).fields):
                try:
                    child = path._attribute(name)  # (a field that some members declare: theirs)
                except (AttributeError, TypeError):
                    continue  # declared differently by members: no path names it, nor does fetch() take it
                inner = child._type()
                if inner is not None:  # within the members that declare it (a sibling may be its type)
                    declaring = {document for document in members if name in _schema_of(document).fields}
                    walk(child, inner, seen | declaring)

    for name, spec in _schema_of(model).fields.items():
        if spec.role == "id":
            continue
        walk(getattr(model, name), spec.type, frozenset({model}))
    return found


# ---- building -------------------------------------------------------------------------------


def _describe(cls: type) -> ModelSchema:
    from bsonic import indexes
    from bsonic._schema import is_pydantic

    internal = _schema_of(cls)
    options = type.__getattribute__(cls, "__bsonic_options__")
    infos = type.__getattribute__(cls, "__bsonic_infos__")
    is_model = bool(options.is_model)
    fields = {name: _field(spec, infos, cls) for name, spec in internal.fields.items()}
    properties = {spec.name: _field(spec, infos, cls) for spec in internal.computed}
    declared: tuple[IndexSchema, ...] = ()
    shard_key: ShardKeySchema | None = None
    entities: dict[str, type] = {}
    attribute: str | None = None
    if is_model and not options.abstract:
        root = indexes.collection_root(cls)
        declared = tuple(_index(index) for index in indexes.model_indexes(cls))
        key = indexes.shard_key_of(cls)
        if key is not None:
            shard_key = ShardKeySchema(tuple(_shard_keys(cls, key)), tuple(name for name, _ in key.keys))
        for klass in (root, *indexes._subclasses(root)):
            entity = type.__getattribute__(klass, "__bsonic_options__").entity
            if entity is not None:
                entities[entity] = klass
        if entities or options.entity is not None:
            attribute = type.__getattribute__(root, "__bsonic_options__").type_attribute or "_type"
    repository = options.repository if isinstance(options.repository, type) else None
    return ModelSchema(
        model=cls,
        kind="model" if is_model else "document",
        pydantic=is_pydantic(cls),
        abstract=bool(options.abstract),
        collection=options.collection if is_model else None,
        database=options.database if is_model else None,
        id=internal.id.name if internal.id is not None else None,
        fields=MappingProxyType(fields),
        properties=MappingProxyType(properties),
        indexes=declared,
        shard_key=shard_key,
        entity=options.entity,
        type_attribute=attribute,
        entities=MappingProxyType(dict(sorted(entities.items()))),
        undeclared=options.undeclared,
        store_none=options.store_none,
        validate_reads=bool(options.validate_reads),
        on_decode_error=options.on_decode_error,
        change_stream_images=bool(options.change_stream_images),
        repository=repository,
        view_on=options.view_on if is_model else None,
        timeseries=options.timeseries if is_model else None,
    )


def _shard_keys(cls: type, key: Any) -> list[tuple[str, int | str]]:
    from bsonic import indexes

    stored = indexes.shard_key_fields(cls)
    return [(path, kind) for (_, path, _), (_, kind) in zip(stored, key.keys, strict=True)]


def _index(index: DeclaredIndex) -> IndexSchema:
    return IndexSchema(
        name=index.name,
        keys=tuple(index.keys),
        fields=tuple(index.fields),
        unique=index.unique,
        expire_after=index.expire_after,
        partial_filter=_frozen(index.partial_filter),
        collation=_frozen(index.collation),
        hidden=index.hidden,
        declared_by=index.declared_by,
        model=index.model,
    )


def _frozen(value: Any) -> Any:
    """A copy of a filter that nothing can change: dicts become read-only mappings, lists tuples."""
    if isinstance(value, dict):
        return MappingProxyType({key: _frozen(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_frozen(item) for item in value)
    return value


def _chosen_by(spec: FieldSpec) -> tuple[str, Mapping[Any, type]] | None:
    chosen = spec.chosen
    if chosen is None:
        return None
    values = chosen.values  # {stored tag: value}
    return chosen.sibling.name, MappingProxyType({values[tag]: member for tag, member in chosen.by_tag.items()})


def _field(spec: FieldSpec, infos: Mapping[str, Any], cls: type) -> FieldSchema:
    info = spec.info
    declared = infos.get(spec.name)
    owner = getattr(declared, "owner", None)
    how, payload = spec.step[2], spec.step[3]
    has_default = how in (DEFAULT, COPY, FACTORY, FACTORY_VALUES)
    default = (copy.deepcopy(payload) if how == COPY else payload) if how in (DEFAULT, COPY) else None
    factory = payload if how in (FACTORY, FACTORY_VALUES) else None
    type_schema = _type(spec.type)
    return FieldSchema(
        name=spec.name,
        stored_name=spec.stored,
        type=type_schema,
        declared_in=owner if isinstance(owner, type) else cls,
        required=spec.init and how == REQUIRED,
        init=spec.init,
        has_default=has_default,
        default=default,
        default_factory=factory,
        factory_takes_values=how == FACTORY_VALUES,
        role=spec.role,
        min_length=info.min_length,
        max_length=info.max_length,
        pattern=info.pattern,
        ge=info.ge,
        gt=info.gt,
        le=info.le,
        lt=info.lt,
        subtype=info.subtype,
        validators=tuple(info.validators),
        unique=info.unique,
        index=info.index,
        immutable=info.immutable or spec.role == "id",
        secret=info.secret,
        repr=info.repr,
        read_names=tuple(info.read_names),
        # A field name; None when a function tells the documents apart (pydantic's Discriminator(function)).
        discriminator=info.discriminator if isinstance(info.discriminator, str) else None,
        chosen_by=_chosen_by(spec),
        on_delete=info.on_delete,
        on_delete_hooks=info.on_delete_hooks,
        owns_files=info.owns_files,
        store_none=not spec.omit_none,
        description=info.description,
        reference=_reference(type_schema),
    )


def _reference(spec: TypeSchema) -> type | None:
    """The model that a type's references point to: of a ``Ref``, or of what a container holds."""
    if spec.kind == "ref":
        return spec.model
    if spec.element is not None:
        return _reference(spec.element)
    return None


def _type(spec: TypeSpec) -> TypeSchema:
    nullable = spec.nullable
    if spec.form == "optional" and spec.inner is not None:
        inner = _type(spec.inner)
        return TypeSchema(
            kind=inner.kind,
            name=spec.name,
            nullable=True,
            bson=tuple(sorted(spec.bson)),
            element=inner.element,
            members=inner.members,
            classes=inner.classes,
            discriminator=inner.discriminator,
            model=inner.model,
            models=inner.models,
            enum=inner.enum,
            values=inner.values,
            codec=inner.codec,
        )
    form = spec.form
    kind: TypeKind = form if form in _KINDS else "any"  # type: ignore[assignment]
    kind_tuple = spec.kind if isinstance(spec.kind, tuple) else ()
    element = _type(spec.element) if spec.element is not None and kind in _CONTAINERS else None
    members: tuple[TypeSchema, ...] = ()
    classes: tuple[type, ...] = ()
    discriminator: str | None = None
    model: type | None = None
    models: Mapping[str, type] | None = None
    enum: type | None = None
    values: tuple[Any, ...] = ()
    codec: Codec[Any] | None = None
    if kind == "union":
        members = tuple(_type(member) for member in spec.members)
    elif kind in ("document", "tagged"):
        classes = tuple(spec.documents)
        if kind == "tagged":
            discriminator = kind_tuple[2] or None  # None: a function tells the classes apart
    elif kind == "ref":
        model = kind_tuple[3]
    elif kind == "refs":
        models = MappingProxyType({stored: target for stored, _, target in kind_tuple[2]})
    elif kind == "enum":
        enum = kind_tuple[2]
        values = tuple(kind_tuple[3])
    elif kind == "literal":
        values = tuple(kind_tuple[3])
    elif kind == "codec":
        found = kind_tuple[3] if len(kind_tuple) > 3 else None
        if found is not None and not type(found).__module__.startswith("bsonic._pydantic"):
            codec = found
    return TypeSchema(
        kind=kind,
        name=spec.name,
        nullable=nullable,
        bson=tuple(sorted(spec.bson)),
        element=element,
        members=members,
        classes=classes,
        discriminator=discriminator,
        model=model,
        models=models,
        enum=enum,
        values=values,
        codec=codec,
    )


# ---- reprs ----------------------------------------------------------------------------------


def _field_line(spec: FieldSchema) -> str:
    stored = "" if spec.stored_name == spec.name else f" -> {spec.stored_name!r}"
    extras: list[str]
    if spec.role == "computed":
        extras = ["stored property"]
    else:
        extras = []
        if spec.role is not None:
            extras.append(spec.role)
        elif spec.required:
            extras.append("required")
        if spec.has_default:
            if spec.default_factory is not None:
                extras.append(f"default_factory={getattr(spec.default_factory, '__name__', 'factory')}")
            elif not spec.secret:
                extras.append(f"default={spec.default!r}")
            else:
                extras.append("default=<secret>")
    for text, on in (
        ("unique", spec.unique),
        ("index", spec.index),
        ("immutable", spec.immutable and spec.role != "id"),
        ("secret", spec.secret),
    ):
        if on:
            extras.append(text)
    for option in ("min_length", "max_length", "pattern", "ge", "gt", "le", "lt", "subtype"):
        value = getattr(spec, option)
        if value is not None:
            extras.append(f"{option}={value!r}")
    if not spec.store_none:
        extras.append("store_none=False")
    if spec.on_delete != "ignore":
        extras.append(f"on_delete={spec.on_delete!r}" + (", hooks=True" if spec.on_delete_hooks else ""))
    if spec.owns_files is not None:
        extras.append(f"owns_files={spec.owns_files!r}")
    if spec.type.codec is not None:
        extras.append(f"codec={type(spec.type.codec).__name__}")
    if spec.chosen_by is not None:
        name, members = spec.chosen_by
        extras.append(
            f"chosen by {name}: " + ", ".join(f"{value!r} -> {member.__name__}" for value, member in members.items())
        )
    return f"{spec.name}: {spec.type.name}{stored}" + (f"  [{', '.join(extras)}]" if extras else "")


def _model_text(schema: ModelSchema) -> str:
    head = f"ModelSchema {schema.model.__name__} ({schema.kind}"
    if schema.pydantic:
        head += ", pydantic"
    if schema.abstract:
        head += ", abstract"
    if schema.collection is not None:
        where = schema.collection if schema.database is None else f"{schema.database}.{schema.collection}"
        head += f", collection {where!r}"
    if schema.view_on is not None:
        head += f", a view of {schema.view_on.__name__}"
    if schema.timeseries is not None:
        meta = schema.timeseries.meta_field
        head += f", time series of {schema.timeseries.time_field!r}" + (f" by {meta!r}" if meta is not None else "")
    lines = [head + ")"]
    lines.extend(f"  {_field_line(spec)}" for spec in schema.fields.values())
    lines.extend(f"  {_field_line(spec)}" for spec in schema.properties.values())
    if schema.entity is not None or schema.entities:
        lines.append(
            f"  entity {schema.entity!r} in {schema.type_attribute!r}; entities: "
            + ", ".join(f"{name!r} ({klass.__name__})" for name, klass in schema.entities.items())
        )
    if schema.shard_key is not None:
        lines.append(f"  {schema.shard_key!r}")
    lines.extend(f"  index {index!r}" for index in schema.indexes)
    return "\n".join(lines)
