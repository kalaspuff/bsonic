"""References loaded with the read that finds their documents, and conditions on what they refer to.

What :meth:`bsonic.Query.fetch` and :meth:`bsonic.Query.join` build (ADR 0042). A query with
``fetch()`` reads as it does without, then the references of each batch with one ``batch_get()`` per
model they refer to (as :func:`bsonic.fetch_refs` reads them); its ``first()`` and ``one()`` read the
document and its references with one ``aggregate`` instead, which saves a round trip (outside a
transaction, which a refused command would abort; when the server refuses that result as larger than
16 MiB, they read the document, then its references, as ``all()`` does). A query with
``join()`` is one ``aggregate``: the query's ``$match`` and ``$sort``, then each document wrapped as
``{"d": <document>}``, a ``$lookup`` of each joined path into ``j0``, ``j1``, ... and a ``$match``
of the conditions on them (``$elemMatch``: one referenced document meets all of a join's
conditions), the ``$skip`` and ``$limit``, the lookups of the fetched paths, and the projection.
``RawBatch.split()`` takes each result apart in Rust: the documents of the model, and the
documents each lookup found, each ``_id`` once, which are decoded once and given to every
reference to them.
"""

from __future__ import annotations

import typing
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from bsonic._core import Ref
from bsonic.expressions import (
    _ABSOLUTE,
    _ARRAYS,
    Condition,
    Path,
    _compile,
    _Context,
    _scoped_all,
    _type_at,
    _unwrap,
    and_,
    declaring_class,
    searches,
    sort_meta,
    sorted_meta,
    sorts_meta,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence

    from bsonic._core import RawBatch
    from bsonic.query import DecodeErrorPolicy, Query
    from bsonic.repository import Repository

#: The key of the document of the model in each result of a joined read.
DOCUMENT: Final = "d"


@dataclass(frozen=True, slots=True)
class Reference:
    """A path of references of the query's model: where they are, and what they point to.

    Attributes:
        path: The path (``House.owner``, ``House.address.landlord``, ``Post.comments.author``).
        names: The attributes from the instance to the references (``("address", "landlord")``).
        key: The stored path (``"address.landlord_id"``).
        targets: The models the references point to: one, or the members of a union
            (``Ref[Post] | Ref[Photo]``, ADR 0056).
        model: The model that declares the path's first field (the query's model, a base or a
            subclass): instances of other classes of the hierarchy hold none.
        stored_names: Of a union, the name stored with the references to each of ``targets``
            (``{"model": name, "id": ...}``), in their order; empty for references to one model.
        levels: Of a union, the arrays the path goes through or ends at (``Post.comments.authors``:
            2), which the field path ``$path`` of an aggregation expression nests; 0 for references
            to one model.
    """

    path: Path[Any]
    names: tuple[str, ...]
    key: str
    targets: tuple[type, ...]
    model: type
    stored_names: tuple[str, ...] = ()
    levels: int = 0

    @property
    def target(self) -> type:
        """The model the references point to, of a path of references to one model.

        Raises:
            TypeError: The references point to one of several models: a ``$lookup`` of them is refused
                before (:func:`looked_up`, ``join()``).
        """
        if len(self.targets) != 1:
            raise TypeError(f"{self.path!r} holds references to one of several models")
        return self.targets[0]

    def refs(self, instances: Iterable[Any]) -> list[Ref[Any]]:
        """The references the path holds in each instance (an instance of another class holds none)."""
        found: list[Ref[Any]] = []
        names = self.names
        model = self.model
        for instance in instances:
            if isinstance(instance, model):
                _collect(instance, names, 0, found)
        return found


def _collect(value: Any, names: tuple[str, ...], at: int, found: list[Ref[Any]]) -> None:
    """Adds the references at ``names[at:]`` inside ``value`` to ``found``, through lists, tuples and sets."""
    while True:
        if value is None:
            return
        kind = type(value)
        if kind is Ref:
            found.append(value)
            return
        if kind in (list, tuple, set, frozenset):
            for item in value:
                _collect(item, names, at, found)
            return
        if at == len(names):
            return
        value = getattr(value, names[at], None)
        at += 1


def reference(model: type, path: object, method: str) -> Reference:
    """The path of references ``path`` of a query of ``model``, checked.

    Raises:
        TypeError: ``path`` is not a path of ``model`` (a base or a subclass) that holds references
            (one, optional, or lists, tuples and sets of them), through embedded documents and
            lists of them; or it names elements or keys (``Post.tags[0]``).
    """
    from bsonic.refs import _targets

    name = model.__name__
    if not isinstance(path, Path):
        raise TypeError(f"{method}() takes a path of references of {name} ({name}.field), got {type(path).__name__}")
    typed = typing.cast("Path[Any]", path)
    if typed._root != _ABSOLUTE or typed._positional() or "[" in typed._python or typed._model is None:
        raise TypeError(
            f"{method}() takes a path of references of {name}, by its fields and those of embedded documents and lists "
            f"of them ({name}.field, {name}.items.field), not {typed!r}, which names elements or keys"
        )
    key = _Context(model).key(typed)  # a path of this model, a base or a subclass
    targets = _targets(typed, f"{method}()")
    names = tuple(typed._python.split("."))
    declaring = declaring_class(typed._model, names[0])
    if len(targets) == 1:
        return Reference(typed, names, key, targets, declaring)
    return Reference(typed, names, key, targets, declaring, stored_names_of(typed), array_levels(typed))


def stored_names_of(path: Path[Any]) -> tuple[str, ...]:
    """The names a union of references at ``path`` stores for each of its members, in their order (ADR 0056)."""
    spec = _unwrap(path._type())
    if spec is not None and spec.form in _ARRAYS:
        spec = _unwrap(spec.element)
    assert spec is not None
    assert spec.form == "refs"
    return tuple(name for name, _, _ in spec.kind[2])  # ("refs", name, [(stored name, id kind, model), ...])


def array_levels(path: Path[Any]) -> int:
    """How many arrays ``path`` goes through or ends at: how deep ``$path`` nests the values it reads."""
    stored = path._stored
    levels = 0
    for depth in range(1, len(stored) + 1):
        spec = _unwrap(_type_at(path, stored[:depth]))
        if spec is not None and spec.form in _ARRAYS:
            levels += 1
    return levels


def references_contain(field: str, value: Any, levels: int) -> dict[str, Any]:
    """An expression: whether ``value`` is one of the references that the field path ``field`` reads.

    ``$items.target`` reads one value per element of ``items``, and an array per array it goes
    through (``levels`` of them): each level is looked into with ``$filter``, a single value (or
    none) taken as an array of it.
    """

    def contains(array: Any, depth: int) -> dict[str, Any]:
        if depth <= 1:
            return {"$in": [value, array]}
        name = f"level{depth}"
        element = f"$${name}"
        inner = contains({"$cond": [{"$isArray": element}, element, [element]]}, depth - 1)
        return {"$gt": [{"$size": {"$filter": {"input": array, "as": name, "cond": inner}}}, 0]}

    refs = {"$cond": [{"$isArray": field}, field, [field]]}
    return {"$let": {"vars": {"refs": refs}, "in": contains("$$refs", levels)}}


def found_filter(
    into: str,
    *,
    union: tuple[str, str, int] | None = None,
    scope: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """The ``$set`` that keeps of the documents a ``$lookup`` put in ``into`` those it should (:func:`found_kept`)."""
    kept = found_kept(into, union=union, scope=scope)
    return {"$set": {into: kept}} if kept is not None else None


def found_by_entities(into: str, scope: Mapping[str, Any]) -> dict[str, Any]:
    """The ``$set`` that empties what a ``$lookup`` put in ``into`` but in the documents of the entities of ``scope``.

    The lookup of a path that a subclass declares (``Dog.toy`` in an aggregation of ``Pet``) finds
    documents for the other classes' fields of the same name too (ADR 0061).
    """
    ((attribute, condition),) = scope.items()
    kept = {"$in": [f"${attribute}", {"$literal": list(condition["$in"])}]}
    return {"$set": {into: {"$cond": [kept, f"${into}", []]}}}


def found_kept(
    into: str,
    *,
    union: tuple[str, str, int] | None = None,
    scope: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """An expression of the documents a ``$lookup`` put in ``into`` that the references point to.

    ``union``: the references are to one of several models (the field path of the references,
    the name stored with those to the looked-up model, and the arrays the path goes through): a
    document is kept where ``{"model": name, "id": its _id}`` is one of the references, since
    the lookup matched ids only, and those of another model may be equal (ADR 0056). ``scope``: the
    looked-up model is a subclass of a polymorphic model, whose own entities are kept. ``None``:
    the lookup keeps all it found.
    """
    conditions: list[dict[str, Any]] = []
    if union is not None:
        named = {"model": {"$literal": union[1]}, "id": "$$found._id"}
        conditions.append(references_contain(union[0], named, union[2]))
    if scope is not None:
        ((attribute, condition),) = scope.items()
        conditions.append({"$in": [f"$$found.{attribute}", {"$literal": list(condition["$in"])}]})
    if not conditions:
        return None
    return {
        "$filter": {
            "input": f"${into}",
            "as": "found",
            "cond": conditions[0] if len(conditions) == 1 else {"$and": conditions},
        }
    }


@dataclass(frozen=True, slots=True)
class Join:
    """A path of references joined with the read, and the conditions on the documents they point to.

    Attributes:
        reference: The path.
        conditions: The conditions (none: the join loads the references and keeps every document).
        target: The model the conditions are on: the references' target, or the member of a union
            that they name (``None``: a union joined without conditions).
    """

    reference: Reference
    conditions: tuple[Condition, ...]
    target: type | None = None


#: One ``$lookup`` of a joined read, ``(reference, target)``: the documents of ``target`` that the
#: references at a path point to. A path of references to one model is one lookup; a union
#: (``Ref[Post] | Ref[Photo]``) is one per member, each keeping the documents whose model and id
#: one of the references names. (A plain tuple: a read makes one per lookup.)
type Lookup = tuple[Reference, type]


def member_of(found: Reference, conditions: Sequence[object], shown: str) -> type | None:
    """The member of a union of references that the conditions of ``join()`` are on (``None``: no conditions).

    Raises:
        TypeError: The conditions name no member's fields, or the fields of several: a document is
            of one model, and a reference matches by the model it names and its id.
    """
    from bsonic.expressions import models_of

    if not conditions:
        return None
    try:
        models = models_of(and_(*typing.cast("tuple[Condition | bool, ...]", tuple(conditions))))
    except TypeError:
        models = set()  # refused by check_conditions(), which says why
    members = [
        target
        for target in found.targets
        if any(issubclass(model, target) or issubclass(target, model) for model in models)
    ]
    if len(members) == 1:
        return members[0]
    names = " or ".join(target.__name__ for target in found.targets)
    first = found.targets[0].__name__
    if members:
        named = " and ".join(member.__name__ for member in members)
        why = f"and they name the fields of {named}, while a document is of one model"
    else:
        why = "and they name the fields of none of them"
    raise TypeError(
        f"join({shown}, ...): its references point to one of several models ({names}), and the conditions are on "
        f"the documents of one of them, which they name by its fields ({first}.field == ...), {why}: join with the "
        f"conditions of one model, and filter by model with {shown}.refers_to(...)"
    )


#: The BSON types of ids that a collation compares other than exactly: text, and what holds text.
_COLLATED: Final = frozenset({"string", "symbol", "object", "array", "*"})


def check_collation(query: Query[Any]) -> None:
    """Refuses a ``collation()`` of a query whose join conditions are on targets whose ids may be text.

    ``$lookup`` compares the references with the ids of their targets by the aggregate's collation:
    with a case-insensitive one, a reference to ``"abc"`` meets the conditions of the document
    ``"ABC"``, and the query returns and counts a document whose reference reads ``None``. A join
    that only loads keys what it found by the exact ids, and ids of other types compare exactly.

    Raises:
        ValueError: The collation is not ``{"locale": "simple"}`` and a join with conditions
            points to a model whose ids may be text.
    """
    from bsonic.expressions import _unwrap

    collation = query._collation
    if collation is None or dict(collation) == {"locale": "simple"}:
        return
    for join in query._joins:
        if not join.conditions:
            continue
        target = join.target
        assert target is not None
        spec = _unwrap(target_repository(query, target)._id_path._type())
        if spec is None or not spec.bson.isdisjoint(_COLLATED):
            name = target.__name__
            raise ValueError(
                f"join({join.reference.path!r}, ...) with collation({collation!r}): $lookup compares the ids of {name} "
                f"with the collation too, and {name}'s ids may be text, so a reference would meet the conditions of a "
                f"document whose id differs (in case, say): find the ids of the {name} documents that meet the "
                f"conditions with the collation first ({name}.find(...).collation(...).ids()), then filter by them "
                "(is_in()), or drop collation()"
            )


def compile_join(join: Join) -> dict[str, Any] | None:
    """The conditions of a join, as the filter of one of the documents it looked up (``None``: none)."""
    if not join.conditions:
        return None
    target = join.target
    assert target is not None
    compiled = _compile(and_(*join.conditions), _Context(target))
    if not sorts_meta(target):
        return compiled
    meta = sorted_meta(target)  # documents as a time series collection stores its meta field (#412)
    return sort_meta(compiled, meta) if meta is not None else compiled


def check_conditions(target: type, conditions: Sequence[object], shown: str) -> tuple[Condition, ...]:
    """The conditions given to ``join()``, checked against the model the references point to.

    Raises:
        TypeError: A condition is not one, or names a path of another model.
    """
    if not conditions:
        return ()
    condition = and_(*typing.cast("tuple[Condition | bool, ...]", tuple(conditions)))
    try:
        text, near = searches((condition,))
    except TypeError:
        text, near = True, False
    if text or near:
        # The conditions go in an $elemMatch of the looked-up documents, where MongoDB refuses both.
        raise TypeError(
            f"join({shown}, ...): MongoDB takes no bsonic.text_search() or near() in the conditions on the documents "
            "a join looks up: use within() or within_distance() there, or search the target model first and filter "
            "on references to the ids it finds (House.owner.is_in(ids))"
        )
    try:
        compiled = _compile(condition, _Context(target))
    except TypeError as error:
        raise TypeError(
            f"join({shown}, ...): the conditions are on the {target.__name__} documents the references point to "
            f"({target.__name__}.field == value): {error}"
        ) from None
    if _has_expr(compiled):
        # The conditions go in an $elemMatch of the looked-up documents, where MongoDB refuses $expr.
        raise TypeError(
            f"join({shown}, ...): a condition compiles to $expr (a comparison of fields or expressions, a size() "
            "bound of a list of documents, or a raw filter with $expr), which MongoDB applies at the top of a filter "
            "only and not to the documents a join looks up; compare fields with values, compare a size with == or "
            "!=, or use an aggregation (aggregate().lookup(...), then match())"
        )
    return (condition,)


def _has_expr(value: object) -> bool:
    """Whether a compiled filter holds ``$expr`` anywhere."""
    if isinstance(value, dict):
        return any(key == "$expr" or _has_expr(item) for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return any(_has_expr(item) for item in value)
    return False


# ---- reading ----------------------------------------------------------------------------------


def target_repository(query: Query[Any], target: type) -> Repository[Any]:
    """The repository that reads the documents of ``target``: through the query's session or client, read preference."""
    from bsonic.refs import _repository

    source = query._repository
    repository = _repository(typing.cast("Any", target), None, source, "fetch()")
    preference = query._read_preference
    if preference is not None:
        repository = repository.with_options(read_preference=preference)
    return repository


def joinable(query: Query[Any], references: Iterable[Reference]) -> bool:
    """Whether a ``$lookup`` can read the targets of ``references``: their collections are in the query's database."""
    return not outside(query, references)


def outside(query: Query[Any], references: Iterable[Reference]) -> type | None:
    """The first target of ``references`` whose collection is in another database than the query's (``None``: none)."""
    database = query._repository.collection.database.name
    client = query._repository.client
    for reference in references:
        for target in reference.targets:
            if client.model(typing.cast("Any", target)).collection.database.name != database:
                return target
    return None


def finds_all(query: Query[Any], references: Iterable[Reference]) -> bool:
    """Whether the repositories of the targets read every document by id (no ``repository=`` class changes ``find()``).

    A ``$lookup`` reads the target's collection as it is, so a read that must go through such a
    class's ``find()`` (the soft-delete pattern) fetches with ``batch_get()`` instead.
    """
    from bsonic.repository import Repository

    return all(
        type(target_repository(query, target)).find is Repository.find
        for reference in references
        for target in reference.targets
    )


async def fetch(query: Query[Any], instances: list[Any], references: Sequence[Reference]) -> None:
    """Loads the references at ``references`` in ``instances``: one ``batch_get()`` per model they point to."""
    refs: list[Ref[Any]] = []
    for reference in references:
        refs.extend(reference.refs(instances))
    if not refs:
        return
    from bsonic.refs import _load

    repositories: dict[type, Repository[Any]] = {}
    for ref in refs:
        model = ref.model
        if model not in repositories:
            repositories[model] = target_repository(query, model)
    await _load(refs, repositories)


def through_paths(
    references: Sequence[Reference], paths: object, method: str, *, starts: Iterable[type] | None = None
) -> tuple[Reference, ...]:
    """The paths of ``through=`` of ``fetch()`` or ``fetch_refs()``, checked: each goes on from what a level loads.

    ``references`` are the paths of the first level, whose targets ``starts`` gives instead when
    there are none (``fetch_refs()`` of references; ``None``: not known, nothing to check).

    Raises:
        TypeError: ``paths`` is not a tuple or list of paths of references; a path is of a model that
            no level loads; or the paths go round (``Region.parent``), which would read without end.
    """
    if isinstance(paths, (Path, str)) or not isinstance(paths, (tuple, list)):
        raise TypeError(
            f"{method}(): through= takes a tuple of paths of references of the models it loads "
            f"(through=(Customer.region,)), got {type(paths).__name__}"
        )
    found: list[Reference] = []
    for path in typing.cast("Sequence[object]", paths):
        if not isinstance(path, Path) or path._model is None:
            raise TypeError(
                f"{method}(): through= takes paths of references of the models it loads (through=(Customer.region,)), "
                f"got {path!r}"
            )
        reference_ = reference(path._model, path, method)
        if not any(known.key == reference_.key and known.model is reference_.model for known in found):
            found.append(reference_)
    _check_cycles(found)
    if starts is None:
        starts = [target for known in references for target in known.targets]
        shown = " or ".join(repr(known.path) for known in references)
    else:
        starts = list(starts)
        shown = " or ".join(model.__name__ for model in starts)
        if not starts:
            return tuple(found)
    reached = list(starts)
    left = list(found)
    while left:
        reachable = [known for known in left if any(_related(known.model, model) for model in reached)]
        if not reachable:
            first = left[0]
            raise TypeError(
                f"through=({first.path!r}): {first.model.__name__} is not what {shown} refers to, nor what another "
                f"path of through= refers to, so no level loads its documents: fetch the path that refers to "
                f"{first.model.__name__} too"
            )
        left = [known for known in left if not any(known is other for other in reachable)]
        reached.extend(target for known in reachable for target in known.targets)
    return tuple(found)


def _related(one: type, other: type) -> bool:
    return issubclass(one, other) or issubclass(other, one)


def _check_cycles(references: Sequence[Reference]) -> None:
    """Refuses paths of ``through=`` that lead back to a model they start from (each level would load another).

    Raises:
        TypeError: A path refers, directly or through others, to the model of a path before it.
    """
    # A depth-first search that visits each path once (by id: a Path's == is a condition): a path
    # on the trail reached again is a cycle; one whose paths were all visited leads to none.
    trail: set[int] = set()
    done: set[int] = set()

    def visit(current: Reference) -> None:
        trail.add(id(current))
        for after in references:
            if not any(_related(target, after.model) for target in current.targets):
                continue
            if id(after) in trail:
                raise TypeError(
                    f"through=: {current.path!r} refers to {after.model.__name__} again, so the levels would go on "
                    "without end: fetch the next levels with bsonic.fetch_refs() of what this one loaded"
                )
            if id(after) not in done:
                visit(after)
        trail.discard(id(current))
        done.add(id(current))

    for start in references:
        if id(start) not in done:
            visit(start)


async def load_through(
    refs: Iterable[Ref[Any]], through: Sequence[Reference], repository: Callable[[type], Repository[Any]]
) -> None:
    """Loads the paths of ``through=`` level by level from the documents ``refs`` hold.

    Each level reads the references that the paths hold in the documents the level before loaded,
    one ``batch_get()`` per model they point to; the paths go round nowhere (:func:`through_paths`),
    so the levels end.
    """
    from bsonic.refs import _load

    seen: set[int] = set()
    level = list(refs)
    while level:
        instances: list[Any] = []
        for ref in level:
            if ref.fetched:
                value = ref.value
                if value is not None and id(value) not in seen:
                    seen.add(id(value))
                    instances.append(value)
        level = [ref for known in through for ref in known.refs(instances)]
        if level:
            repositories: dict[type, Repository[Any]] = {}
            for ref in level:
                if ref.model not in repositories:
                    repositories[ref.model] = repository(ref.model)
            await _load(level, repositories)


def lookups(query: Query[Any], looked: Sequence[Lookup], first: int) -> list[dict[str, Any]]:
    """The stages that look up the documents of ``looked`` into ``j<first>``, ``j<first + 1>``, ..."""
    stages: list[dict[str, Any]] = []
    for position, (reference, target) in enumerate(looked, start=first):
        other = target_repository(query, target)
        into = f"j{position}"
        union = None
        local = f"{DOCUMENT}.{reference.key}"
        if reference.stored_names:  # {"model": name, "id": id}: the ids, then those the references name
            name = reference.stored_names[reference.targets.index(target)]
            union = (f"${local}", name, reference.levels)
            local = f"{local}.id"
        stages.append(
            {"$lookup": {"from": other.collection.name, "localField": local, "foreignField": "_id", "as": into}}
        )
        scope = other._scope
        if union is not None or scope is not None:  # else the lookup keeps all it found
            kept = found_filter(into, union=union, scope=scope)
            assert kept is not None
            stages.append(kept)
    return stages


def pipeline(
    query: Query[Any],
    *,
    limit: int | None,
    keyset: bool = False,
    projection: dict[str, Any] | None = None,
    load: bool = True,
    sort: bool = True,
) -> list[dict[str, Any]]:
    """The ``aggregate`` pipeline of a read of a query with joins (or of ``first()`` with fetches).

    ``load``: the documents the references point to are read too (``False`` for ``ids()``,
    ``count()`` and ``exists()``, which need only the joins' conditions); ``projection``: in place
    of the query's (stored keys of the model's documents).
    """
    joins = query._joins
    filtering = [join for join in joins if join.conditions]
    stages: list[dict[str, Any]] = [{"$match": _scoped_joins(query, filtering)}]
    order = query._sort_document(keyset=keyset) if sort else None
    if order:
        stages.append({"$sort": order})
    loading = _loading(query, load)
    window: list[dict[str, Any]] = []
    if query._skip:
        window.append({"$skip": query._skip})
    if limit is not None:
        window.append({"$limit": limit})
    if not filtering:  # the documents are chosen before any lookup (a $sort and its $limit go together)
        stages.extend(window)
    stages.append({"$replaceWith": {DOCUMENT: "$$ROOT"}})
    if filtering:
        stages.extend(lookups(query, _filtering(query), 0))
    for position, join in enumerate(filtering):
        compiled = compile_join(join)
        assert compiled is not None
        stages.append({"$match": {f"j{position}": {"$elemMatch": compiled}}})
    if filtering:
        stages.extend(window)
    if load:
        stages.extend(lookups(query, loading, len(filtering)))
    shown = projection if projection is not None else query._projection(keyset=keyset)
    looked_up = len(filtering) + len(loading) if load else 0
    if shown is not None:
        if any(shown.values()):  # an inclusion (of the wrapped document's fields only), and the lookups' arrays
            fields = {f"{DOCUMENT}.{key}": 1 for key, value in shown.items() if value}
            fields.update({f"j{position}": 1 for position in range(looked_up)})
        else:
            fields = {f"{DOCUMENT}.{key}": 0 for key in shown}
        stages.append({"$project": fields})
    elif not load and filtering:
        stages.append({"$project": {f"j{position}": 0 for position in range(len(filtering))}})
    return stages


def _scoped_joins(query: Query[Any], filtering: Sequence[Join]) -> dict[str, Any]:
    """The query's filter, limited to the entities whose class declares the paths of joins with conditions.

    ``Pet.find().join(Dog.toy, Ball.color == "red")`` finds dogs only: a ``Cat`` may store a ``toy``
    of its own, which the lookup of balls would match by id (ADR 0061).
    """
    document = query._filter(below=1)  # ({"pipeline": [{"$match": ...}]})
    if not filtering:
        return document
    context = _Context(query._repository.model_class)
    scopes: list[dict[str, Any]] = []
    for join in filtering:
        scope = context.scope(join.reference.path)
        if scope is not None and scope not in scopes:
            scopes.append(scope)
    scoped = _scoped_all(dict(document), scopes)  # (a copy: the query keeps its filter's parts)
    if scoped.keys() != document.keys():  # (nested one level deeper: the cursor's values too)
        query._fits(scoped, 1, None)
    return scoped


def _filtering(query: Query[Any]) -> list[Lookup]:
    """The lookups of the joins with conditions, whose ``$match`` follows them (``j0``, ``j1``, ...)."""
    return [(join.reference, join.target) for join in query._joins if join.conditions and join.target]


def _loading(query: Query[Any], load: bool) -> list[Lookup]:
    """The lookups that load references and keep every document, after those of :func:`_filtering`.

    The joins without conditions, the members of a union that a join's conditions are not on, and
    (``load``) the paths of ``fetch()`` that a lookup reads.
    """
    found: list[Lookup] = []
    for join in query._joins:
        reference = join.reference
        targets = reference.targets
        if len(targets) == 1:  # references to one model: the lookup of a join without conditions
            if not join.conditions:
                found.append((reference, targets[0]))
            continue
        found.extend((reference, target) for target in targets if not join.conditions or target is not join.target)
    if load:
        found.extend((reference, target) for reference in fetched(query) for target in reference.targets)
    return found


def loaded_lookups(query: Query[Any]) -> list[Lookup]:
    """The lookups of a joined read, in the order of their arrays (``j0``, ``j1``, ...)."""
    return [*_filtering(query), *_loading(query, True)]


def fetched(query: Query[Any]) -> list[Reference]:
    """The paths of ``fetch()`` that an aggregate of the query looks up: those no ``join()`` loads already.

    A path whose target is in another database, or whose repository's ``find()`` leaves documents
    out, is read after each batch instead (:func:`fetched_apart`), as ``fetch()`` alone reads it.
    """
    joined = {join.reference.key for join in query._joins}
    return [reference for reference in query._fetch if reference.key not in joined and looked_up(query, reference)]


def fetched_apart(query: Query[Any]) -> tuple[Reference, ...]:
    """The paths of ``fetch()`` that an aggregate of the query cannot look up, read with ``batch_get()`` after it."""
    joined = {join.reference.key for join in query._joins}
    return tuple(
        reference for reference in query._fetch if reference.key not in joined and not looked_up(query, reference)
    )


def looked_up(query: Query[Any], reference: Reference) -> bool:
    """Whether ``$lookup`` stages read what ``fetch()`` would read for ``reference`` (one per model of a union)."""
    return joinable(query, (reference,)) and finds_all(query, (reference,))


def decode(query: Query[Any], batch: RawBatch, policy: DecodeErrorPolicy) -> list[Any]:
    """The results of a joined read as instances of the model, their references loaded."""
    looked = loaded_lookups(query)
    documents, found = batch.split(DOCUMENT, [f"j{position}" for position in range(len(looked))])
    instances = query._load_batch(documents, policy)
    by_model: dict[type, dict[Any, Any]] = {}
    from bsonic.refs import id_key

    for (reference, model), targets in zip(looked, found, strict=True):
        repository = target_repository(query, model)
        known = by_model.setdefault(model, {})
        key = id_key(repository)
        if len(targets):
            name = repository._id_name
            for target in repository._load_batch(targets, repository._on_decode_error):
                known[key(getattr(target, name))] = target
        union = bool(reference.stored_names)
        for ref in reference.refs(instances):
            if union and not issubclass(ref.model, model):
                continue  # a reference to another member: its own lookup loads it
            ref._set_value(known.get(key(ref.key)))
    return instances


def unwrapped(data: bytes) -> bytes:
    """The document of the model in one result of a joined read (its first element, ``d``)."""
    from bsonic import _core

    documents, _ = _core.RawBatch.from_documents([data]).split(DOCUMENT, [])
    return documents.documents()[0]
