"""Delete rules of references: ``field(on_delete=...)`` and ``bsonic.OnDelete(...)`` (ADR 0038).

A field of references (``Ref[Author]``, optional, or a list, tuple or set of them) may declare
what a delete of a document it refers to does to the documents that hold it:

* ``"cascade"`` deletes them, and applies their own rules;
* ``"nullify"`` sets the field to ``None`` (an optional reference);
* ``"pull"`` removes the reference from the list;
* ``"deny"`` refuses the delete while one holds it (:class:`~bsonic.errors.ReferencedError`);
* ``"ignore"`` (the default) leaves the reference dangling, as a model without rules does.

A field of GridFS file ids may declare that the document owns the files
(``field(owns_files="attachments")``, ADR 0058): a delete of the document, a cascade's too,
deletes them once it is applied (after its transaction commits). Those rules are :class:`Rule`
objects too (``action == "files"``), of the model that holds the field, so that every delete
that applies rules applies them; their files are read with the documents' ids (a projection)
and deleted by :meth:`Applying.delete_files`.

The rule is declared where the reference is, and the delete of the referenced model applies it:
the rules of a model are those of the model classes that exist in the process (the registry of
ADR 0035, models defined in functions included), found again when a model class is created.
Every delete of the model layer applies them, in a transaction with the delete, or refuses
before any I/O (batches): see :class:`Applying` and the functions below, which the repository,
queries and transactions call. A model that no rule refers to pays one comparison per delete.
"""

from __future__ import annotations

import asyncio
import typing
import weakref
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal

from bsonic import _core
from bsonic._core import ObjectId, Ref
from bsonic._utils import with_article
from bsonic.errors import (
    BsonicError,
    ReferencedError,
    UnsupportedTopologyError,
    WriteConcernError,
    WriteOutcomeUnknownError,
)
from bsonic.events import EventKind

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Iterator, Sequence

    from bsonic._schema import FieldSpec, Schema, TypeSpec
    from bsonic.attributes import OnDeleteRule
    from bsonic.client import Client
    from bsonic.expressions import Condition, Path
    from bsonic.query import Query
    from bsonic.repository import HookSkips, Repository, _Prepared
    from bsonic.session import Session

#: How many levels of ``"cascade"`` a delete follows: deeper, it is refused (``ReferencedError``),
#: and nothing is deleted. A document is deleted once however many paths lead to it, so cycles end.
MAX_DEPTH: Final = 32

#: How many documents the cascades of one delete may delete by default (``max_cascade=``): more,
#: and the delete is refused (``ReferencedError``), and nothing is deleted.
MAX_CASCADE: Final = 10_000

#: Ids per command of a rule: a ``$in`` of each thousand (as ``batch_get()`` reads them).
_CHUNK: Final = 1000

#: The forms of the fields that hold several references.
_MANY: Final = frozenset({"list", "tuple", "set", "frozenset"})

#: The forms of the values of a field of GridFS file ids (the id types of buckets).
_FILE_IDS: Final = frozenset({"objectid", "str", "int", "uuid"})

#: What a rule does: a delete rule of references, or ``"files"``: the documents own GridFS files.
type RuleAction = OnDeleteRule | Literal["files"]

#: A token of the model classes that exist, replaced by a new one when a model class is created:
#: the rules are found again on the next delete. A new object each time, never a counter, so that
#: two classes created at once (threads without the GIL) cannot leave it as one of them found it.
_generation: object = object()


def model_created(cls: type | None = None) -> None:
    """Notes that a model class was created (its rules, or a class that its rules refer to).

    The class is marked as created: a class whose definition raised has no mark, and its schema
    failing again later does not make every delete raise (:func:`_schema`).
    """
    global _generation  # a cache's token, not application state (AGENTS.md, ADR 0038)
    if cls is not None:
        type.__setattr__(cls, "__bsonic_created__", True)
    _generation = object()


# ---- declarations ------------------------------------------------------------------------------


def reference(spec: TypeSpec) -> tuple[tuple[type, ...], bool] | None:
    """The models a field of references refers to, and whether it holds several; ``None`` for other fields.

    ``Ref[M]`` and ``Ref[M] | None`` hold one; a list, tuple, set or frozenset of them (optional
    too, with optional elements) several. A union of references (``Ref[Post] | Ref[Photo]``,
    ADR 0056) refers to each of its models.
    """
    base = spec.inner if spec.form == "optional" and spec.inner is not None else spec
    many = False
    if base.form in _MANY and base.element is not None:
        many = True
        base = base.element
        if base.form == "optional" and base.inner is not None:
            base = base.inner
    if base.form == "refs":
        return tuple(
            typing.cast("type", model) for _, _, model in base.kind[2]
        ), many  # ("refs", name, [(name, id kind, model), ...])
    if base.form != "ref":
        return None
    target = base.kind[3]  # ("ref", name, id kind, the model class)
    assert isinstance(target, type)
    return (target,), many


def check_fields(
    cls: type, specs: Sequence[FieldSpec], computed: Sequence[FieldSpec], *, is_model: bool, pydantic: bool
) -> tuple[FieldSpec, ...]:
    """The fields of ``cls`` that declare a delete rule, checked when its schema is built.

    Raises:
        TypeError: A rule on a field that holds no references, on an embedded document, a rule
            that the field cannot take (``"nullify"`` of a required reference or of a list,
            ``"pull"`` of one reference), a rule that changes an immutable field or a model's
            stored properties, or a subclass that changes the rule of a field of its base.
    """
    name = cls.__name__
    option = "bsonic.OnDelete" if pydantic else "on_delete="
    ruled: list[FieldSpec] = []
    for spec in specs:
        rule = spec.info.on_delete
        if spec.info.on_delete_hooks and rule in ("ignore", "deny"):
            hooks = f"bsonic.OnDelete({rule!r}, hooks=True)" if pydantic else "hooks=True"
            raise TypeError(
                f"{name}.{spec.name}: {hooks} runs the hooks of the documents that a delete rule deletes or changes, "
                f"and {_spelled(rule, pydantic)} {'declares no rule' if rule == 'ignore' else 'changes none'}: "
                f"declare {_spelled('cascade', pydantic)}, 'nullify' or 'pull' with it, or leave it out"
            )
        if rule == "ignore":
            continue
        where = f"{name}.{spec.name}"
        said = f"bsonic.OnDelete({rule!r})" if pydantic else f"on_delete={rule!r}"
        if not is_model and not type.__getattribute__(cls, "__bsonic_options__").abstract:
            raise TypeError(
                f"{where}: {option} declares what a delete does to the documents that hold the reference, and {name} "
                "is an embedded document: declare the rule on a model's own field of references"
            )
        found = reference(spec.type)
        if found is None:
            raise TypeError(
                f"{where}: {option} is for a field of references (Ref[Author], Ref[Author] | None, Ref[Post] | "
                f"Ref[Photo], or a list, tuple or set of them), and {spec.name} is {spec.type.name}"
            )
        sources = [_view_source(target) for target in found[0]]
        if all(source is not None for source in sources):
            view, source = found[0][0], typing.cast("type", sources[0])
            raise TypeError(
                f"{where}: {said} applies when a document it refers to is deleted, and {view.__name__} is a view of "
                f"{source.__name__}'s collection, whose documents are deleted as {source.__name__}'s, never as "
                f"{view.__name__}'s, so the rule would never apply: refer to {source.__name__} "
                f"(Ref[{source.__name__}]) for it to apply, or leave out {option}"
            )
        many = found[1]
        if rule == "nullify" and many:
            raise TypeError(
                f"{where}: {said} sets one reference to None, and {spec.name} holds several: "
                f"{_spelled('pull', pydantic)} removes the reference from it"
            )
        if rule == "nullify" and not spec.type.nullable:
            raise TypeError(
                f"{where}: {said} sets the field to None, which {spec.type.name} does not take: declare it "
                f"{spec.type.name} | None"
            )
        if rule == "pull" and not many:
            raise TypeError(
                f"{where}: {said} removes a reference from a list, and {spec.name} holds one: "
                f"{_spelled('nullify', pydantic)} sets it to None"
            )
        if rule == "pull" and spec.info.min_length:
            raise TypeError(
                f"{where}: {said} may leave fewer references than min_length={spec.info.min_length}, which nothing "
                "can check as the rule removes them: drop min_length, or use 'cascade' or 'deny'"
            )
        if rule in ("nullify", "pull") and spec.info.immutable:
            raise TypeError(
                f"{where}: {said} changes the field, which cannot change once stored (immutable, or a shard key's): "
                "use 'cascade' or 'deny'"
            )
        if rule in ("nullify", "pull") and computed:
            names = ", ".join(item.name for item in computed)
            raise TypeError(
                f"{where}: {said} updates the documents that hold the reference by a filter, which cannot compute "
                f"the stored properties of {name} ({names}): use 'cascade' or 'deny'"
            )
        ruled.append(spec)
    _check_bases(cls, specs, pydantic)
    return tuple(ruled)


def _view_source(model: type) -> type | None:
    """The model whose collection ``model``'s is a view of (``view_on=``), ``None`` when it is no view's."""
    try:
        options = type.__getattribute__(model, "__bsonic_options__")
    except AttributeError:
        return None
    return getattr(options, "view_on", None)


def _spelled(rule: str, pydantic: bool, *, hooks: bool = False) -> str:
    if pydantic:
        return f"bsonic.OnDelete({rule!r}, hooks=True)" if hooks else f"bsonic.OnDelete({rule!r})"
    return f"on_delete={rule!r}, hooks=True" if hooks else f"on_delete={rule!r}"


def file_ids(spec: TypeSpec) -> bool | None:
    """Whether a field of GridFS file ids holds several; ``None`` for a field of other values.

    ``ObjectId``, ``str``, ``int`` and ``uuid.UUID`` (the id types of buckets) hold one, optional
    too; a list, tuple, set or frozenset of them (optional too, with optional elements) several.
    """
    base = spec.inner if spec.form == "optional" and spec.inner is not None else spec
    many = False
    if base.form in _MANY and base.element is not None:
        many = True
        base = base.element
        if base.form == "optional" and base.inner is not None:
            base = base.inner
    return many if base.form in _FILE_IDS else None


def check_files(cls: type, specs: Sequence[FieldSpec], *, is_model: bool, pydantic: bool) -> tuple[FieldSpec, ...]:
    """The fields of ``cls`` that own GridFS files (``field(owns_files=...)``), checked when its schema is built.

    Raises:
        TypeError: The option on a field that holds no file ids, on a field with a codec, on an
            embedded document, or a subclass that changes the bucket of a field of its base.
    """
    name = cls.__name__
    option = "bsonic.OwnsFiles" if pydantic else "owns_files="
    owned: list[FieldSpec] = []
    for spec in specs:
        bucket = spec.info.owns_files
        if bucket is None:
            continue
        where = f"{name}.{spec.name}"
        if not is_model and not type.__getattribute__(cls, "__bsonic_options__").abstract:
            raise TypeError(
                f"{where}: {option} declares that a model's documents own the files whose ids the field holds, and "
                f"{name} is an embedded document: declare it on a model's own field of file ids"
            )
        if spec.info.codec is not None:
            raise TypeError(
                f"{where}: {option} reads the file ids as the field stores them, and a codec stores another value: "
                "declare the field as ObjectId, str, int or uuid.UUID (or a list of them) without a codec"
            )
        if file_ids(spec.type) is None:
            raise TypeError(
                f"{where}: {option} is for a field of GridFS file ids (ObjectId, str, int or uuid.UUID, optional, "
                f"or a list, tuple or set of them), and {spec.name} is {spec.type.name}"
            )
        owned.append(spec)
    _check_file_bases(cls, specs, pydantic)
    return tuple(owned)


def _owns(bucket: str | None, pydantic: bool) -> str:
    if bucket is None:
        return "no owns_files=" if not pydantic else "no bsonic.OwnsFiles"
    return f"bsonic.OwnsFiles({bucket!r})" if pydantic else f"owns_files={bucket!r}"


def _check_file_bases(cls: type, specs: Sequence[FieldSpec], pydantic: bool) -> None:
    """Refuses a subclass that changes the bucket of a field of a base whose documents it shares.

    A base with a collection deletes the files of every document of the collection, the
    subclass's too, with its own bucket. A subclass may own files where its base does not.
    """
    for base in cls.__mro__[1:]:
        own = type.__getattribute__(base, "__dict__")
        options = own.get("__bsonic_options__")
        infos = own.get("__bsonic_infos__")
        if options is None or not options.is_model or options.collection is None or not isinstance(infos, dict):
            continue
        for spec in specs:
            declared = infos.get(spec.name)
            if declared is None or declared.info.owns_files is None:
                continue
            bucket = declared.info.owns_files
            if spec.info.owns_files != bucket:
                raise TypeError(
                    f"{cls.__name__}.{spec.name}: {base.__name__}.{spec.name} declares {_owns(bucket, pydantic)}, "
                    f"which applies to every {base.__name__} document, those of {cls.__name__} too: a subclass keeps "
                    f"it (declare {_owns(bucket, pydantic)} here as well)"
                )


def _check_bases(cls: type, specs: Sequence[FieldSpec], pydantic: bool) -> None:
    """Refuses a subclass that changes the rule of a field of a base whose documents it shares.

    A base with a collection applies its rule to every document of the collection, the
    subclass's too, so a subclass keeps it. A subclass may add a rule where its base has none.
    """
    for base in cls.__mro__[1:]:
        own = type.__getattribute__(base, "__dict__")
        options = own.get("__bsonic_options__")
        infos = own.get("__bsonic_infos__")
        if options is None or not options.is_model or options.collection is None or not isinstance(infos, dict):
            continue
        for spec in specs:
            declared = infos.get(spec.name)
            if declared is None or declared.info.on_delete == "ignore":
                continue
            rule = declared.info.on_delete
            if spec.info.on_delete != rule or spec.info.on_delete_hooks != declared.info.on_delete_hooks:
                said = _spelled(rule, pydantic, hooks=declared.info.on_delete_hooks)
                raise TypeError(
                    f"{cls.__name__}.{spec.name}: {base.__name__}.{spec.name} declares {said}, which applies to every "
                    f"{base.__name__} document, those of {cls.__name__} too: a subclass keeps the rule (declare "
                    f"{said} here as well)"
                )


# ---- the registry ------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Rule:
    """A delete rule as deletes apply it: a field of the class whose repository finds the documents that hold it.

    Classes are held weakly, so that a model class that nothing else holds is freed.

    Attributes:
        holder: The class: the first class of the collection (from its base) that declares the
            field with this rule, whose documents all follow it.
        field: The field's name.
        stored: Its stored name.
        action: ``"cascade"``, ``"nullify"``, ``"deny"`` or ``"pull"``; ``"files"`` for a field of
            file ids whose documents own the files (``owns_files=``).
        targets: The models the field refers to (several: a union of references, ``Ref[Post] | Ref[Photo]``);
            for ``"files"``, the holder: the rule applies to deletes of its own documents.
        many: The field holds several references (a list, tuple or set), or several file ids.
        bucket: For ``"files"``: the logical name of the files' GridFS bucket.
        hooks: The rule runs the hooks of the documents it deletes or changes (``hooks=True``, ADR 0059).
        read_names: For ``"files"``: the field's old keys (``read_names=``), where a document
            written before a rename holds the file ids (as reads take them).
    """

    holder: weakref.ref[type]
    field: str
    stored: str
    action: RuleAction
    targets: tuple[weakref.ref[type], ...]
    many: bool
    bucket: str | None = None
    hooks: bool = False
    read_names: tuple[str, ...] = ()

    def related(self, model: type) -> list[type]:
        """The models the field refers to whose documents may be of ``model`` (bases or subclasses of it).

        Several for a union of subclasses of ``model`` (``Ref[Dog] | Ref[Cat]`` and a delete of ``Animal``).
        """
        found: list[type] = []
        for held in self.targets:
            target = held()
            if target is not None and (issubclass(model, target) or issubclass(target, model)):
                found.append(target)
        return found

    @property
    def union(self) -> bool:
        """The field holds references to one of several models, stored with the model's name."""
        return len(self.targets) > 1

    @property
    def where(self) -> str:
        holder = self.holder()
        return f"{holder.__name__ if holder is not None else '?'}.{self.field}"

    @property
    def said(self) -> str:
        """The rule as its field declares it: ``on_delete='cascade'``, ``owns_files='attachments'``."""
        if self.action == "files":
            return f"owns_files={self.bucket!r}"
        return f"on_delete={self.action!r}, hooks=True" if self.hooks else f"on_delete={self.action!r}"


#: The rules found, by the class that declares the collection of their targets, and the generation
#: of the model classes they were found at.
_found: tuple[object, weakref.WeakKeyDictionary[type, tuple[Rule, ...]]] | None = None


def _index() -> weakref.WeakKeyDictionary[type, tuple[Rule, ...]]:
    """The rules of the model classes that exist, found again once a model class was created since."""
    global _found  # a cache of what the classes declare (AGENTS.md, ADR 0038)
    current = _generation  # read first: a class created while they are found makes them stale
    found = _found
    if found is not None and found[0] is current:
        return found[1]
    index = _find()
    _found = (current, index)
    return index


def _find() -> weakref.WeakKeyDictionary[type, tuple[Rule, ...]]:
    """Walks the model classes (``bsonic.declared_models()``'s registry, local ones too) for their rules.

    Raises:
        TypeError: A model declares a rule and its schema cannot be built (a class its
            annotations name is not defined): its rules cannot be told, so no delete may skip them.
    """
    from bsonic._schema import schema_of
    from bsonic.indexes import _model_classes, collection_root

    by_root: dict[type, list[Rule]] = {}
    seen: set[tuple[type, str]] = set()
    for cls in _model_classes():
        options = type.__getattribute__(cls, "__bsonic_options__")
        if not options.is_model or options.abstract or options.collection is None:
            continue
        schema = _schema(cls)
        if schema is None or not (schema.delete_rules or schema.owned_files):
            continue
        for spec in schema.delete_rules:
            holder = _holder(cls, spec)
            if (holder, spec.name) in seen:
                continue
            seen.add((holder, spec.name))
            declared = schema_of(holder).fields[spec.name]
            found = reference(declared.type)
            assert found is not None  # checked when the schema was built
            targets, many = found
            rule = Rule(
                weakref.ref(holder),
                spec.name,
                declared.stored,
                declared.info.on_delete,
                tuple(weakref.ref(target) for target in targets),
                many,
                hooks=declared.info.on_delete_hooks,
            )
            for root in dict.fromkeys(collection_root(target) for target in targets):
                by_root.setdefault(root, []).append(rule)
        for spec in schema.owned_files:
            holder = _file_holder(cls, spec)
            if (holder, f"files:{spec.name}") in seen:
                continue
            seen.add((holder, f"files:{spec.name}"))
            declared = schema_of(holder).fields[spec.name]
            many = file_ids(declared.type)
            assert many is not None  # checked when the schema was built
            rule = Rule(
                weakref.ref(holder),
                spec.name,
                declared.stored,
                "files",
                (weakref.ref(holder),),
                many,
                declared.info.owns_files,
                read_names=tuple(declared.info.read_names),
            )
            by_root.setdefault(collection_root(holder), []).append(rule)
    return weakref.WeakKeyDictionary({root: tuple(rules) for root, rules in by_root.items()})


def _schema(cls: type) -> Schema | None:
    """The schema of a model class, built now if it was not.

    ``None`` for a class that bsonic refused when it was created (its definition raised, and no
    application can use it), and for one that names a class not defined yet and declares no rule.

    Raises:
        TypeError: The class declares a rule and names a class not defined yet, or its schema
            cannot be built for another reason now (a class it names has no codec).
    """
    from bsonic._schema import schema_of

    schema = type.__getattribute__(cls, "__dict__").get("__bsonic_schema__")
    if schema is not None:
        return schema
    try:
        return schema_of(cls)
    except Exception as error:
        # An annotation that names a class not defined (yet), or one that resolved to what the field
        # cannot hold: a model that declares a rule makes every delete raise rather than skip it. A
        # class whose definition raised (no __bsonic_created__) is one no application can use.
        own = type.__getattribute__(cls, "__dict__")
        if not isinstance(error, NameError) and not own.get("__bsonic_created__"):
            return None
        infos = own.get("__bsonic_infos__") or {}
        ruled = [
            (name, f"on_delete={declared.info.on_delete!r}")
            for name, declared in infos.items()
            if declared.info.on_delete != "ignore"
        ] + [
            (name, f"owns_files={declared.info.owns_files!r}")
            for name, declared in infos.items()
            if declared.info.owns_files is not None
        ]
        if not ruled:
            return None  # a model that cannot be used, with no rule to apply
        name, rule = ruled[0]
        raise TypeError(
            f"{cls.__name__}.{name} declares {rule}, and the schema of {cls.__name__} cannot be built "
            f"({type(error).__name__}: {error}), so the rules of its references cannot be told and no delete of a "
            "model may skip them: fix the model (define what its annotations name, give a type a codec), or "
            "delete with rules=False"
        ) from error


def _holder(cls: type, spec: FieldSpec) -> type:
    """The class whose repository applies the rule of ``spec`` to the documents of ``cls``.

    The first class of the collection that declares the field with the same rule: its documents,
    those of its subclasses too, follow it (a subclass keeps the rule of its base).
    """
    from bsonic._schema import schema_of

    for klass in reversed(cls.__mro__):
        options = type.__getattribute__(klass, "__dict__").get("__bsonic_options__")
        if options is None or not options.is_model or options.collection is None:
            continue
        declared = schema_of(klass).fields.get(spec.name)
        if (
            declared is not None
            and declared.info.on_delete == spec.info.on_delete
            and declared.info.on_delete_hooks == spec.info.on_delete_hooks
        ):
            return klass
    return cls


def _file_holder(cls: type, spec: FieldSpec) -> type:
    """The first class of ``cls``'s collection that declares the field of ``spec`` with the same bucket."""
    from bsonic._schema import schema_of

    for klass in reversed(cls.__mro__):
        options = type.__getattribute__(klass, "__dict__").get("__bsonic_options__")
        if options is None or not options.is_model or options.collection is None:
            continue
        declared = schema_of(klass).fields.get(spec.name)
        if declared is not None and declared.info.owns_files == spec.info.owns_files:
            return klass
    return cls


def related(rule: Rule, model: type) -> bool:
    """Whether documents of ``model`` may be what the rule's field refers to (its target, a base or a subclass)."""
    return bool(rule.related(model))


def rules_for(model: type) -> tuple[Rule, ...]:
    """The rules of the references to documents of ``model``: those a delete of its documents applies.

    Raises:
        TypeError: A model that declares a rule cannot be built (see :func:`_find`).
    """
    from bsonic.indexes import collection_root

    rules = _index().get(collection_root(model))
    if not rules:
        return ()
    return tuple(rule for rule in rules if rule.holder() is not None and related(rule, model))


def check_shared(
    model: type,
    namespace: tuple[str, str],
    namespace_of: Callable[[type], tuple[str, str]],
    cascade: str | None = None,
) -> None:
    """Refuses deletes of ``model`` while another model of its collection, of another class hierarchy, has rules.

    The rules are keyed by class: a reference to an ``Author`` follows the deletes of ``Author``
    and its subclasses. A model of the same documents that is not one of them
    (``class AuthorName(bsonic.Model, collection="authors")``) would delete them without the
    rules, whether the delete starts there or a cascade reaches them (``cascade`` names it:
    ``"delete() of an Author cascades through Book.author"``).

    Raises:
        TypeError: Another root model of the collection (``namespace_of`` gives the database and
            collection a model's repository writes to) is the target of rules.
    """
    from bsonic.indexes import collection_root

    root = collection_root(model)
    for other, rules in _index().items():
        live = [rule for rule in rules if rule.holder() is not None]
        if other is root or not live:
            continue
        try:
            shared = namespace_of(other) == namespace
        except Exception:  # noqa: BLE001 - a model this client cannot place is not of its collections
            shared = False
        if not shared:
            continue
        named = [f"{rule.where} ({rule.said})" for rule in live]
        subject = f"the deletes of {_a(model)}" if cascade is None else f"{cascade} to {model.__name__} documents"
        own = [rule for rule in _index().get(root, ()) if rule.holder() is not None]
        without = f"{'say' if cascade is None else 'delete with'} rules=False to delete without the rules"
        if own and cascade is None:  # rules refer to both models, so a delete through either would skip the other's
            refer = ", ".join(sorted({rule.where for rule in (*live, *own)}))
            one = f"one model of the collection ({other.__name__} or {model.__name__})"
            way_out = f"have {refer} refer to {one}, or {without}"
        elif cascade is None:
            way_out = f"delete through {other.__name__}, or {without}"
        else:  # a cascade deletes through this model: the other's references must refer to it
            refer = ", ".join(sorted({rule.where for rule in live}))
            way_out = f"have {refer} refer to {model.__name__} instead, or {without}"
        raise TypeError(
            f"{subject}: {other.__name__} is a model of the same collection ({namespace[1]}), and "
            f"{', '.join(named)} {_verb(live)} its documents, whose rules bsonic "
            f"keys by class and would not apply to a delete of {model.__name__} documents, so nothing was deleted: "
            f"{way_out}"
        )


def held_by(root: type) -> tuple[Rule, ...]:
    """The rules of the fields of the models of ``root``'s collection (for the index lint)."""
    from bsonic.indexes import collection_root

    return tuple(
        rule
        for rules in _index().values()
        for rule in rules
        if rule.action != "files" and (holder := rule.holder()) is not None and collection_root(holder) is root
    )


def _verb(rules: Sequence[Rule]) -> str:
    """``refers to`` (references alone), else ``applies to`` (owned files among them)."""
    if all(rule.action != "files" for rule in rules):
        return "refers to" if len(rules) == 1 else "refer to"
    return "applies to" if len(rules) == 1 else "apply to"


def describe(rules: Sequence[Rule]) -> str:
    """The rules as the subject of a message: ``Book.author (on_delete='cascade') refers to it``.

    Fields that own files: ``Attachment.file_id (owns_files='attachments') names files its delete deletes``.
    """
    parts: list[str] = []
    references = [rule for rule in rules if rule.action != "files"]
    owned = [rule for rule in rules if rule.action == "files"]
    if references:
        parts.append(f"{_listed(references)} {_verb(references)} it")
    if owned:
        parts.append(f"{_listed(owned)} {'names' if len(owned) == 1 else 'name'} files that its delete deletes")
    return ", and ".join(parts)


def _listed(rules: Sequence[Rule]) -> str:
    names = [f"{rule.where} ({rule.said})" for rule in rules]
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _entities(rule: Rule) -> frozenset[str | None] | None:
    """The entities (type attribute values) of the documents whose files a rule of files deletes.

    ``None`` for every document of the collection: the rule of the class that declares it (whose
    subclasses keep it). A class without an entity of its own stores its documents without the
    type attribute: ``None`` among the entities stands for them.
    """
    from bsonic._schema import subclasses
    from bsonic.indexes import collection_root

    holder = rule.holder()
    if holder is None or collection_root(holder) is holder:
        return None
    return frozenset(
        type.__getattribute__(klass, "__bsonic_options__").entity for klass in (holder, *subclasses(holder))
    )


def files_only(rules: Sequence[Rule]) -> bool:
    """Whether ``rules`` are all fields that own files: a delete applies them without a transaction."""
    return all(rule.action == "files" for rule in rules)


def check_max_cascade(value: object, method: str) -> None:
    """Refuses a ``max_cascade=`` that is not a count of documents or ``None``, before any I/O.

    Raises:
        TypeError: Not an ``int`` (a ``bool`` is none) or ``None``.
        ValueError: A negative count.
    """
    if value is None:
        return
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(
            f"{method}(max_cascade=...) takes how many documents the delete's cascades may delete (an int), or None "
            f"for no bound, not {type(value).__name__}"
        )
    if value < 0:
        raise ValueError(f"{method}(max_cascade={value}): the bound is a count of documents, 0 or more (or None)")


def refuse_batch(model: type, rules: Sequence[Rule], method: str) -> None:
    """Refuses a delete of a batch whose model has rules: a batch cannot apply them.

    Raises:
        ValueError: Always (callers check that there are rules).
    """
    left = "the files behind" if files_only(rules) else "the references dangling"
    raise ValueError(
        f"{method}() of {_a(model)}: {describe(rules)}, and a batch cannot apply delete rules (its "
        "writes each have their own outcome, and the rules run in a transaction with their delete): delete it with "
        "delete(), or in client.transaction() with tx.delete(); or say rules=False to delete it without applying "
        f"them, leaving {left}"
    )


# ---- applying them -----------------------------------------------------------------------------


def _chunks(values: Sequence[Any]) -> Iterator[Sequence[Any]]:
    for start in range(0, len(values), _CHUNK):
        yield values[start : start + _CHUNK]


def _path(holder: type, field: str) -> Path[Any]:
    paths: dict[str, Path[Any]] = type.__getattribute__(holder, "__bsonic_paths__")
    return paths[field]


def stored(repository: Repository[Any], condition: Condition | bool) -> Query[Any]:
    """The documents of ``repository``'s entities that meet ``condition``, all that are stored.

    Never through a ``find()`` of the application's repository (``repository=``), which may leave
    documents out (a soft delete's filter): the rules' writes by filter reach every document, so
    what they read must too.
    """
    from bsonic.repository import Repository

    return Repository.find(repository, condition)


@dataclass(frozen=True, slots=True)
class _Deny:
    """A ``"deny"`` rule to check: its condition, on the documents of its repository, and what it guards."""

    rule: Rule
    repository: Repository[Any]
    condition: Condition
    #: The model of the documents it refers to, and how many cascades from the delete they are.
    deleted: type
    depth: int
    #: The delete it guards: its method and model, and what the caller tells it by (a transaction's write).
    method: str
    model: type
    tag: Any


@dataclass(slots=True)
class _Write:
    """A write of a rule, for the documents of ``deleted`` with ``ids``, which the delete deletes.

    Without a transaction, a cascade may keep a document it planned to delete (it no longer
    refers to what is deleted): :meth:`Applying.write` then sends the writes of the next level
    for the documents deleted only, by :attr:`make` with fewer ids.

    Attributes:
        deleted: The class of the documents whose rule the write applies.
        ids: Their ids.
        make: Builds the write for some of ``ids``: what sends it.
        send: The write for every one of ``ids``.
        children: For a cascade without a transaction: the repository and the ids of what its
            delete deletes, read afterwards to tell which were kept.
        counts: For a cascade in a transaction that deletes by its filter without reading the
            ids: the bound of its delete, which counts what it deleted once sent.
    """

    deleted: type
    ids: Sequence[Any]
    make: Callable[[Sequence[Any]], Callable[[], Awaitable[object]]]
    send: Callable[[], Awaitable[object]]
    children: tuple[Repository[Any], Sequence[Any]] | None = None
    #: A cascade's delete by filter whose documents were not read: what it deletes counts then.
    counts: tuple[_Budget, Rule, type] | None = None


@dataclass(slots=True)
class _Budget:
    """How many documents the cascades of one delete deleted, and how many they may (``max_cascade=``)."""

    limit: int | None
    method: str
    model: type
    tag: Any
    count: int = 0


class Applying:
    """The rules that a delete applies: planned by reading what they reach, then written.

    In a transaction that bsonic opened for the delete, :meth:`plan` reads the ids that a cascade
    needs to follow further, :meth:`write` sends the rules' writes, and :meth:`check_denies`
    then looks for a document that still refers to what was deleted (the transaction's reads see
    its writes). Without one (``atomic=False``), or in a transaction of the application's
    (``ahead=True``), which a refusal must leave as it was since the application may catch the
    error and commit, :meth:`plan` reads the ids of everything a cascade deletes, and
    :meth:`check_denies` runs before anything is written, leaving out the documents the delete
    deletes; the delete and :meth:`write` follow.

    Every command goes through the ``Collection`` of a repository (of the session, when there is
    one), so that middleware, events, spans and ``collect()`` see it.
    """

    def __init__(
        self,
        client: Client,
        session: Session | None,
        method: str,
        model: type,
        *,
        ahead: bool = False,
        skip: HookSkips = None,
        earlier: Applying | None = None,
        gone: bool = False,
        written: Collection[str] = (),
    ) -> None:
        self.client = client
        #: The collections (full names) that writes of the same transaction reach before the
        #: rules are planned: one they created is not listed outside it, and is never skipped.
        self.written = written
        #: The plan follows the delete of its documents (a plan again without a transaction): a
        #: failure of it leaves them deleted.
        self.gone = gone
        self.session = session
        self.method = method
        self.model = model
        self.transaction = session is not None and session.in_transaction
        #: The ``"deny"`` rules are checked before anything is written (see the class's docstring).
        self.ahead = ahead or not self.transaction
        #: The plan comes before the application's transaction sent anything (see :meth:`_absent`).
        self._application = ahead and self.transaction
        #: What the delete deletes, by the class that declares the collection: each id by its
        #: encoded form (the cycle check), with its value.
        self.deleted: dict[type, dict[bytes, Any]] = {}
        self.writes: list[_Write] = []
        #: While :meth:`write` runs without a transaction: the documents that a cascade kept, by the
        #: class that declares their collection, and the writes of their rules, which wait for a
        #: later cascade that deletes them.
        self._kept: dict[type, set[bytes]] = {}
        self._waiting: dict[type, dict[bytes, list[tuple[_Write, Any]]]] = {}
        self.denies: list[_Deny] = []
        #: What the delete being planned is told by (see :meth:`plan`), and the one refused.
        self._tag: Any = None
        self.refused: Any = None
        #: How many documents the cascades of the delete being planned deleted, and may.
        self._budget = _Budget(None, method, model, None)
        #: The GridFS files that the documents the delete deletes own (``owns_files=``), by the
        #: class that declares their collection and the key of each document's id: (rule, file id).
        #: Without a transaction, only those of the documents found deleted (:attr:`_confirmed`)
        #: are deleted.
        self._files: dict[type, dict[bytes, list[tuple[Rule, Any]]]] = {}
        self._confirmed: dict[type, set[bytes]] = {}
        #: The rules of fields that own files, by the model whose documents are read.
        self._owners: dict[type, tuple[Rule, ...]] = {}
        self._scopes: dict[type, tuple[str, tuple[frozenset[str | None] | None, ...]]] = {}
        #: The hooks of the documents that rules with ``hooks=True`` reach (ADR 0059): which the
        #: delete skips (``skip_hooks()``), the plan whose ``before_*`` hooks ran already (a plan
        #: again of what a delete without a transaction deleted follows the one before it: the
        #: hooks it ran do not run again, see :meth:`_ran`), and the ``after_*`` hooks to run once
        #: the delete applied: the repository, the instance, the hooks' kind, what they skip, and
        #: for a delete, its collection's class and the id's key.
        self.skip: HookSkips = skip
        self._earlier = earlier
        self._after: list[tuple[Repository[Any], Any, str, HookSkips, type, bytes | None]] = []
        self._hooked: set[tuple[str, type, bytes]] = set()
        #: The documents that the call names (``("delete", root, key)``): their hooks are the call's.
        self._named: set[tuple[str, type, bytes]] = set()
        #: The documents that rules with hooks changed, read again once every write was sent: by
        #: repository and skips, the repository, its collection's class, the skips, and the ids by key.
        self._updated: dict[tuple[int, HookSkips], tuple[Repository[Any], type, HookSkips, dict[bytes, Any]]] = {}
        #: Without a transaction: the documents that cascades were found to have deleted, by the
        #: class that declares their collection (their ``after_delete`` hooks run).
        self._removed: dict[type, set[bytes]] = {}

    def _repository(self, model: type) -> Repository[Any]:
        session = self.session
        return session.model(model) if session is not None else self.client.model(model)

    def deleting(self, model: type, ids: Sequence[Any], *, named: bool = False) -> list[Any]:
        """Notes that the delete deletes the documents of ``model`` with ``ids``: those it did not already.

        ``named``: the call names them (their hooks are the call's, never a rule's).
        """
        from bsonic.indexes import collection_root

        root = collection_root(model)
        seen = self.deleted.setdefault(root, {})
        id_path = self._repository(root)._id_path
        new: list[Any] = []
        for value in ids:
            key = _core.encode({"_id": id_path._encode(value)})
            if key not in seen:
                seen[key] = value
                new.append(value)
            if named:
                self._hooked.add(("delete", root, key))
                self._named.add(("delete", root, key))
        return new

    async def plan(
        self,
        model: type,
        ids: Sequence[Any],
        *,
        method: str | None = None,
        tag: Any = None,
        max_cascade: int | None = None,
    ) -> None:
        """Plans the rules of the documents of ``model`` with ``ids`` (which the delete deletes) and of their cascades.

        One :class:`Applying` may plan the rules of several deletes (the writes of a transaction):
        ``method`` names each, and ``tag`` is what :attr:`refused` holds when one of its rules
        refuses it. ``max_cascade`` bounds how many documents its cascades delete (``None``: no
        bound): those read are counted here, and those a cascade in a transaction deletes by its
        filter without reading them as :meth:`write` sends it.

        Raises:
            ReferencedError: A cascade goes deeper than :data:`MAX_DEPTH`, or the cascades delete
                more documents than ``max_cascade``.
        """
        self.model = model
        if method is not None:
            self.method = method
        self._tag = tag
        self._budget = _Budget(max_cascade, self.method, model, tag)
        level: list[tuple[type, list[Any]]] = [(model, self.deleting(model, ids, named=True))]
        depth = 0
        while level:
            following: list[tuple[type, list[Any]]] = []
            for deleted, deleted_ids in level:
                if not deleted_ids:
                    continue
                # (The files of the documents are read with their ids: see owned().)
                reached = [
                    (rule, holder)
                    for rule in rules_for(deleted)
                    if (holder := rule.holder()) is not None and rule.action != "files"
                ]
                absent = await self._absent([holder for _, holder in reached])
                for rule, holder in reached:
                    if holder not in absent:
                        await self._plan_rule(rule, holder, deleted, deleted_ids, depth, following)
                    elif rule.action == "cascade":
                        self._check_cascade(
                            holder, rule
                        )  # (a misconfigured cascade is refused whether or not it reaches documents)
            level = following
            depth += 1

    async def _absent(self, holders: Sequence[type]) -> set[type]:
        """The models among ``holders`` whose collections do not exist: their rules reach no document.

        A sharded cluster aborts a transaction that touches a collection that does not exist yet
        (``TransientTransactionError``: its shards do not know its sharding status), once for each
        such collection, and bsonic's transaction then plans and runs the hooks again each time
        (ADR 0059). One ``listCollections`` for each database, of the collections not found to
        exist before (those are remembered by the client), settles it. Asked after the
        transaction sent its first command, so that a collection absent now was absent from the
        snapshot it reads: skipping its rule is what the rule would have done. In the
        application's transaction, which may have sent nothing yet, nothing is skipped, nor are
        the collections that earlier writes of ``client.transaction()`` reach (:attr:`written`):
        one they created is listed outside the transaction only once it commits.
        """
        if self._application or not holders:
            return set()
        found = self.client._rule_collections
        asking: dict[str, tuple[Any, dict[str, list[type]]]] = {}  # by database: its handle, the models by name
        for holder in dict.fromkeys(holders):
            collection = self.client.model(holder).collection
            if collection.full_name not in found and collection.full_name not in self.written:
                database = collection.database
                asking.setdefault(database.name, (database, {}))[1].setdefault(collection.name, []).append(holder)
        absent: set[type] = set()
        for database, names in asking.values():
            try:
                reply = await database.command(
                    {"listCollections": 1, "filter": {"name": {"$in": list(names)}}, "nameOnly": True}
                )
            except BsonicError:  # (it may not list collections: its rules apply as they did)
                reply = {"cursor": {"firstBatch": [{"name": name} for name in names]}}
            cursor = reply.get("cursor") or {}
            listed = {entry["name"] for entry in cursor.get("firstBatch") or []}
            if cursor.get("id"):  # never seen (servers answer it in one batch): apply the rules
                listed = set(names)
            for name, models in names.items():
                if name in listed:
                    found.add(f"{database.name}.{name}")
                else:
                    absent.update(models)
        return absent

    async def _plan_rule(
        self,
        rule: Rule,
        holder: type,
        deleted: type,
        ids: Sequence[Any],
        depth: int,
        following: list[tuple[type, list[Any]]],
    ) -> None:
        from bsonic.expressions import and_

        repository = self._repository(holder)
        path = _path(holder, rule.field)
        if rule.action == "cascade":
            self._check_cascade(holder, rule)
        # A union stores the model's name with the id: the conditions compare references to each
        # member the deleted documents may be (a delete of a base: each of its subclasses in the union).
        targets = rule.related(deleted) if rule.union else []

        def values(part: Sequence[Any]) -> Sequence[Any]:
            return [Ref(target, value) for target in targets for value in part] if targets else part

        def referring(part: Sequence[Any]) -> Condition:
            return path.contains_any(values(part)) if rule.many else path.is_in(values(part))

        def nullify(part: Sequence[Any]) -> Callable[[], Awaitable[object]]:
            return self._update(repository, referring(part), path.set(None))

        def pull(part: Sequence[Any]) -> Callable[[], Awaitable[object]]:
            held = values(part)
            return self._update(repository, referring(part), path.pull(lambda element: element.is_in(held)))

        def delete(part: Sequence[Any]) -> Callable[[], Awaitable[object]]:
            return self._delete(repository, referring(part))

        def changing(part: Sequence[Any]) -> Any:
            if rule.action == "nullify":
                return path.set(None)
            held = values(part)
            return path.pull(lambda element: element.is_in(held))

        if rule.hooks:  # the documents are read whole, and their hooks run (ADR 0059)
            for part in _chunks(ids):
                if rule.action == "cascade":
                    await self._cascade_hooked(rule, holder, repository, deleted, part, referring, depth, following)
                else:
                    await self._update_hooked(rule, holder, repository, deleted, part, referring, changing)
            return
        for part in _chunks(ids):
            condition = referring(part)
            if rule.action == "deny":
                self.denies.append(
                    _Deny(rule, repository, condition, deleted, depth, self.method, self.model, self._tag)
                )
            elif rule.action == "nullify":
                self._add(deleted, part, nullify)
            elif rule.action == "pull":
                self._add(deleted, part, pull)
            elif not self.ahead and depth < MAX_DEPTH and not rules_for(holder):
                # Nothing to follow, nor to leave out of the denies: what it deletes counts once sent.
                self._add(deleted, part, delete)
                if self._budget.limit is not None:
                    self.writes[-1].counts = (self._budget, rule, holder)
            else:
                found = await self._ids(repository, condition)
                new = self.deleting(holder, found)
                self._count(self._budget, len(new), rule, holder, deleted)
                if new and depth >= MAX_DEPTH:
                    self.refused = self._tag
                    raise ReferencedError(
                        f"{self.method}() of {_a(self.model)}: the cascade of {rule.where} (on_delete='cascade') goes "
                        f"deeper than {MAX_DEPTH} levels, which bsonic does not follow, so nothing was deleted: delete "
                        "the deepest documents first",
                        model=holder,
                        field=rule.field,
                        target=deleted,
                    )
                if new:
                    following.append((holder, new))
                if self.transaction:
                    self._add(deleted, part, delete)
                else:
                    # What was read, and still refers to what is deleted; what it deleted is read
                    # after it when the documents have rules of their own, which apply to those only.
                    followed = bool(rules_for(holder))
                    for found_part in _chunks(found):

                        def cascade(part: Sequence[Any], found_part: Sequence[Any] = found_part) -> Any:
                            return self._delete(
                                repository, and_(referring(part), repository._id_path.is_in(found_part))
                            )

                        self._add(deleted, part, cascade, (repository, found_part) if followed else None)

    async def _read_whole(
        self, repository: Repository[Any], condition: Condition, *, planning: bool = True
    ) -> list[Any]:
        """The documents of ``repository`` that meet ``condition``, read whole (as instances).

        Every one of them, whatever the model's ``on_decode_error=``: the rule's writes reach the
        ids read only, so one left out (``"skip"``) would be neither deleted nor changed, and its
        hooks cannot run on what does not fit the model.

        Raises:
            DocumentDecodeError: A document does not fit the model (as the rules are planned: nothing
                of the delete is applied).
        """
        from bsonic.errors import DocumentDecodeError

        # A function of the model's may repair a document; what it leaves out, or any document under
        # "raise" or "skip", is refused, with the document's id as reads say it (and no advice to skip).
        given = repository._on_decode_error
        repair = given if callable(given) else None

        def policy(error: DocumentDecodeError) -> Any:
            repaired = repair(error) if repair is not None else None
            if repaired is None:
                raise repository._located(error, policy=False)
            return repaired

        query = stored(repository, condition).on_decode_error(policy)
        if not self.transaction:
            query = query.read_preference("primary")  # what is stored now
        try:
            return await query.all()
        except DocumentDecodeError as error:
            if not planning:  # (read again after the writes: those are told of by the caller's notes)
                raise
            reads = (
                f"{self.method}() of {_a(self.model)}: a delete rule with hooks=True reads the "
                f"{repository.model_class.__name__} documents it reaches whole to run their hooks, and this one does "
                "not fit the model"
            )
            if self.gone:  # (the caller's note says what was deleted)
                error.add_note(f"{reads}, so the rules were not applied: fix or delete the document")
            else:
                error.add_note(
                    f"{reads}, so nothing was deleted: fix or delete the document, or delete with rules=False"
                )
            raise

    async def _cascade_hooked(
        self,
        rule: Rule,
        holder: type,
        repository: Repository[Any],
        deleted: type,
        part: Sequence[Any],
        referring: Callable[[Sequence[Any]], Condition],
        depth: int,
        following: list[tuple[type, list[Any]]],
    ) -> None:
        """Plans the cascade of ``rule`` with ``hooks=True`` for the documents of ``deleted`` with ``part`` ids.

        The documents it deletes are read whole, and their ``before_delete`` hooks run now, before
        the delete writes anything of theirs (one that raises stops the delete); their
        ``after_delete`` hooks run once it applied (:meth:`run_after`), for those it deleted.
        """
        from bsonic.attributes import MISSING
        from bsonic.expressions import and_
        from bsonic.indexes import collection_root
        from bsonic.models import _get

        instances = await self._read_whole(repository, referring(part))
        if not instances:
            return
        id_name = repository._id_name
        found = [_get(instance, id_name) for instance in instances]
        new = self.deleting(holder, found)
        self._count(self._budget, len(new), rule, holder, deleted)
        if new and depth >= MAX_DEPTH:
            self.refused = self._tag
            raise ReferencedError(
                f"{self.method}() of {_a(self.model)}: the cascade of {rule.where} (on_delete='cascade') goes "
                f"deeper than {MAX_DEPTH} levels, which bsonic does not follow, so nothing was deleted: delete "
                "the deepest documents first",
                model=holder,
                field=rule.field,
                target=deleted,
            )
        if new:
            following.append((holder, new))
        root = collection_root(holder)
        key = self._key(root)
        documents: list[bytes] = []
        for instance in instances:
            marked = key(_get(instance, id_name))
            # Once for each document: not again for one that another rule with hooks reaches, nor
            # for those the call names (their hooks are the call's), but for one that a cascade
            # without hooks planned first (it runs none).
            hooked = ("delete", root, marked)
            if hooked in self._hooked:
                continue
            self._hooked.add(hooked)
            if not self._ran(hooked):
                await self._hook(repository, instance, "before_delete", self.skip)
            raw = _get(instance, "_bsonic_raw")
            if raw is not None and raw is not MISSING:
                documents.append(bytes(raw))
            self._after.append((repository, instance, "after_delete", self.skip, root, marked))
        self.own(holder, documents, confirmed=False)  # (in a transaction, all; else those found deleted)
        id_path = repository._id_path
        for found_part in _chunks(found):

            def cascade(part: Sequence[Any], found_part: Sequence[Any] = found_part) -> Any:
                return self._delete(repository, and_(referring(part), id_path.is_in(found_part)))

            self._add(deleted, part, cascade, None if self.transaction else (repository, found_part))

    async def _update_hooked(
        self,
        rule: Rule,
        holder: type,
        repository: Repository[Any],
        deleted: type,
        part: Sequence[Any],
        referring: Callable[[Sequence[Any]], Condition],
        changing: Callable[[Sequence[Any]], Any],
    ) -> None:
        """Plans a ``"nullify"`` or ``"pull"`` with ``hooks=True`` for the documents of ``deleted`` with ``part`` ids.

        The documents it changes are read whole, and their ``before_update`` hooks run now; their
        ``after_update`` hooks run once the delete applied (:meth:`run_after`), on the documents
        read again once every write of the rules was sent (in the transaction, when there is one):
        see :meth:`_read_updated`. Without a transaction, a cascade may keep some of the documents
        of ``part`` (:meth:`write`): the update then changes, and runs the hooks of, those that
        refer to the others only.
        """
        from bsonic.expressions import and_
        from bsonic.indexes import collection_root
        from bsonic.models import _get

        instances = await self._read_whole(repository, referring(part))
        if not instances:
            return
        root = collection_root(holder)
        key = self._key(root)
        id_name = repository._id_name
        found = [_get(instance, id_name) for instance in instances]
        # What each document refers to (by the key of the id), to tell which an update for fewer
        # of part's ids changes.
        target = self._key(collection_root(deleted))
        targets = rule.related(deleted) if rule.union else None
        refers: dict[bytes, set[bytes]] = {}
        for instance in instances:
            value = _get(instance, rule.field)
            held = value if rule.many and isinstance(value, list | tuple | set | frozenset) else (value,)
            refers[key(_get(instance, id_name))] = {
                target(ref.id) for ref in held if isinstance(ref, Ref) and (targets is None or ref.model in targets)
            }
        for instance in instances:
            marked = ("before_update", root, key(_get(instance, id_name)))
            if marked not in self._hooked:  # (once, though several of its references are deleted)
                self._hooked.add(marked)
                if not self._ran(marked):
                    await self._hook(repository, instance, "before_update", self.skip)
        id_path = repository._id_path
        # What the update changed is read again once every write of the rules was sent (an
        # after_update hook sees the document as all of them left it): see _read_updated().
        updated = self._updated.setdefault((id(repository), self.skip), (repository, root, self.skip, {}))[3]
        for found_part in _chunks(found):

            def update(
                part: Sequence[Any], found_part: Sequence[Any] = found_part, planned: int = len(part)
            ) -> Callable[[], Awaitable[object]]:
                send = self._update(repository, and_(referring(part), id_path.is_in(found_part)), changing(part))
                changed: Sequence[Any] = found_part
                if len(part) < planned:  # some of what they refer to was kept: those that refer to the rest
                    sent_ids = {target(value) for value in part}
                    changed = [value for value in found_part if refers[key(value)] & sent_ids]

                async def sent() -> object:
                    result = await send()
                    updated.update((key(value), value) for value in changed)
                    return result

                return sent

            self._add(deleted, part, update)

    async def _read_updated(self) -> None:
        """Reads the documents that rules with ``hooks=True`` changed, as all the rules' writes left them.

        For their ``after_update`` hooks, which :meth:`run_after` runs.
        """
        from bsonic.models import _get

        updated, self._updated = self._updated, {}
        for repository, root, skip, ids in updated.values():
            key = self._key(root)
            id_name = repository._id_name
            for part in _chunks(list(ids.values())):
                for instance in await self._read_whole(repository, repository._id_path.is_in(part), planning=False):
                    marked = ("after_update", root, key(_get(instance, id_name)))
                    if marked not in self._hooked:
                        self._hooked.add(marked)
                        self._after.append((repository, instance, "after_update", skip, root, None))

    def _ran(self, marked: tuple[str, type, bytes]) -> bool:
        """Whether the plan before this one (:attr:`_earlier`) ran the ``before_*`` hook of ``marked``.

        It ran those of the documents its rules reached, not those of the documents the call
        named: one of those kept by the delete (changed since it was read) that a cascade of this
        plan deletes after all runs its ``before_delete`` hook here, before that cascade is sent.
        """
        earlier = self._earlier
        return earlier is not None and marked in earlier._hooked and marked not in earlier._named

    async def _hook(self, repository: Repository[Any], instance: Any, kind: str, skip: HookSkips) -> None:
        """Runs the hooks of ``kind`` of a document that a rule deletes or changes: the model's, then the client's."""
        from bsonic.repository import _run_hooks

        schema = _schema(type(instance))
        if schema is None:
            return
        operation = "delete" if kind.endswith("_delete") else "update"
        await _run_hooks(instance, schema, kind, skip=skip, repository=repository, operation=operation)

    async def run_after(self) -> None:
        """Runs the ``after_*`` hooks of the documents that rules with ``hooks=True`` deleted or changed.

        Once the delete applied: in bsonic's transaction, after it committed; in the application's,
        before it commits (as the ``after_delete`` hooks of the delete itself). Without a
        transaction, the ``after_delete`` hooks of the documents found deleted only. A hook that
        raises does not keep the others from running: the first error is raised after them.

        Raises:
            Exception: The first hook that raised, once every hook ran.
        """
        if not self._after:
            return
        hooks, self._after = self._after, []
        failed: list[Exception] = []
        for repository, instance, kind, skip, root, marked in hooks:
            if kind == "after_delete":
                if not self.transaction and marked not in self._removed.get(root, ()):
                    continue  # kept: a cascade without a transaction deletes what still refers only
                object.__setattr__(instance, "_bsonic_raw", None)
            if repository.session is not None and repository.session.ended:
                # The session of the transaction bsonic opened, which ended with it: the hooks run
                # outside it, as the deleted document's own after_delete hooks do (HookContext.session).
                repository = repository._outside()
            try:
                await self._hook(repository, instance, kind, skip)
            except Exception as error:  # noqa: BLE001 - raised once every hook ran
                failed.append(error)
        if failed:
            raise failed[0]

    def _count(self, budget: _Budget, count: int, rule: Rule, holder: type, deleted: type) -> None:
        """Counts ``count`` documents that the cascade of ``rule`` deletes, against the bound of their delete.

        Raises:
            ReferencedError: The cascades of the delete delete more documents than it allows.
        """
        budget.count += count
        limit = budget.limit
        if limit is None or budget.count <= limit:
            return
        self.refused = budget.tag
        raise ReferencedError(
            f"{budget.method}() of {_a(budget.model)}: its cascades delete more than max_cascade={limit} documents "
            f"(the cascade of {rule.where} (on_delete='cascade') reached {budget.count}), so nothing was deleted: "
            f"say max_cascade= with a larger bound (or None for no bound) to delete them in this one delete, or "
            f"delete the {holder.__name__} documents that refer to it first",
            model=holder,
            field=rule.field,
            target=deleted,
        )

    def _add(
        self,
        deleted: type,
        ids: Sequence[Any],
        make: Callable[[Sequence[Any]], Callable[[], Awaitable[object]]],
        children: tuple[Repository[Any], Sequence[Any]] | None = None,
    ) -> None:
        self.writes.append(_Write(deleted, ids, make, make(ids), children))

    def _check_cascade(self, holder: type, rule: Rule) -> None:
        """Refuses a cascade to documents that another model of their collection is the target of rules for.

        Raises:
            TypeError: See :func:`check_shared`.
        """
        client = self.client
        check_shared(
            holder,
            self._repository(holder)._namespace(),
            lambda other: client.model(other)._namespace(),
            f"{self.method}() of {_a(self.model)} cascades through {rule.where}",
        )

    def _update(
        self, repository: Repository[Any], condition: Condition, action: Any
    ) -> Callable[[], Awaitable[object]]:
        write = repository._plan_update_many(condition, (action,), False, "update_many")
        return lambda: repository._send_update_many(write)

    def _delete(self, repository: Repository[Any], condition: Condition) -> Callable[[], Awaitable[object]]:
        write = repository._plan_delete_many(condition)
        return lambda: repository._send_delete_many(write)

    async def _ids(self, repository: Repository[Any], condition: Condition) -> list[Any]:
        query = stored(repository, condition)
        if not self.transaction:
            query = query.read_preference("primary")  # what is stored now
        # A cascade to documents that own files reads the files' ids with theirs, and deletes the
        # files once the documents are: in a transaction, all of them (as it commits); without
        # one, those the cascade's delete deleted (write() reads which).
        return await self.read_ids(query, confirmed=False)

    # ---- files that the documents own (owns_files=, ADR 0058) ----------------------------------

    def owned(self, model: type) -> tuple[Rule, ...]:
        """The rules of the fields that own files of the documents of ``model`` (its subclasses' too).

        Raises:
            TypeError: Two models of the collection store file ids of different buckets under one name.
        """
        found = self._owners.get(model)
        if found is None:
            found = tuple(rule for rule in rules_for(model) if rule.action == "files")
            buckets: dict[str, Rule] = {}
            for rule in found:
                other = buckets.setdefault(rule.stored, rule)
                if other.bucket != rule.bucket:
                    raise TypeError(
                        f"{self.method}() of {_a(self.model)}: {other.where} ({other.said}) and {rule.where} "
                        f"({rule.said}) store file ids of different buckets under the same name ({rule.stored!r}) in "
                        "one collection, so the bucket of a document's files cannot be told: give one of them "
                        "another stored_name, or delete with rules=False"
                    )
            self._owners[model] = found
        return found

    def _scope(self, model: type) -> tuple[str, tuple[frozenset[str | None] | None, ...]]:
        """The type attribute of ``model``'s collection, and the entities each rule of :meth:`owned` applies to.

        ``None``: every document of the collection (a rule of the class that declares it). A
        subclass's field owns the files of its own documents only: another subclass may store
        the ids of files it does not own under the same name.
        """
        from bsonic.indexes import collection_root

        found = self._scopes.get(model)
        if found is None:
            attribute = type.__getattribute__(collection_root(model), "__bsonic_options__").type_attribute or "_type"
            found = (attribute, tuple(_entities(rule) for rule in self.owned(model)))
            self._scopes[model] = found
        return found

    def projection(self, model: type) -> dict[str, int] | None:
        """What a read of the documents of ``model`` that the delete deletes reads: their ids, and their files'.

        With the type attribute when a subclass's field owns files, which its documents' alone do.
        """
        owned = self.owned(model)
        if not owned:
            return None
        attribute, scopes = self._scope(model)
        tagged = {attribute: 1} if any(scope is not None for scope in scopes) else {}
        return {"_id": 1, **{key: 1 for rule in owned for key in (rule.stored, *rule.read_names)}, **tagged}

    async def read_ids(self, query: Query[Any], *, confirmed: bool) -> list[Any]:
        """The ids of the documents ``query`` finds (as ``Query.ids()`` reads them), noting their files.

        ``confirmed``: the delete deletes them all, or is undone with them (a transaction's).

        Raises:
            DocumentDecodeError: A stored ``_id`` does not fit the model's id type.
        """
        from bsonic.query import _not_fitting, _value_kind_of

        repository = query._repository
        model = repository.model_class
        projection = self.projection(model)
        if projection is None:
            return await query.ids()
        kind = _value_kind_of(repository._id_path._type())
        ids: list[Any] = []
        errors: list[tuple[str, str]] = []
        documents: list[bytes] = []
        with repository.client._model_span(model, "ids"):
            async with query._raw_cursor(projection=projection) as raw:
                async for batch in raw:
                    for data in batch.documents():
                        found = _core.decode_fields(data, lambda name: kind if name == "_id" else None, errors)
                        if errors:
                            raise _not_fitting(
                                model,
                                repository._id_name,
                                f"the _id of {with_article(model.__name__)} document",
                                errors,
                            )
                        ids.append(found.get("_id"))
                        documents.append(data)
        self.own(model, documents, confirmed=confirmed)
        return ids

    def own(self, model: type, documents: Sequence[bytes], *, confirmed: bool = True) -> None:
        """Notes the files that ``documents`` (of ``model``, which the delete deletes) own.

        ``confirmed``: they are deleted (or will be, as the transaction commits); otherwise
        :meth:`confirm` says which were.
        """
        owned = self.owned(model)
        if not owned or not documents:
            return
        from bsonic.indexes import collection_root

        root = collection_root(model)
        files = self._files.setdefault(root, {})
        marked = self._confirmed.setdefault(root, set()) if confirmed else None
        attribute, scopes = self._scope(model)
        for data in documents:
            document = _core.RawDocument(data)
            key = _core.encode({"_id": document["_id"]})
            found = files.setdefault(key, [])
            entity = document.get(attribute) if any(scope is not None for scope in scopes) else None
            for rule, scope in zip(owned, scopes, strict=True):
                if scope is not None and entity not in scope:
                    continue  # a document of another class of the collection, which does not own them
                # Where reads take the field from: its key, else the first old name the document has.
                name = rule.stored
                if name not in document:
                    name = next((old for old in rule.read_names if old in document), name)
                value = document.get(name)
                for item in value if isinstance(value, list) else (value,):
                    if item is not None:
                        found.append((rule, item))
            if marked is not None:
                marked.add(key)

    def confirm(self, model: type, ids: Sequence[Any]) -> None:
        """Notes that the documents of ``model`` with ``ids`` were deleted: their files are deleted too."""
        from bsonic.indexes import collection_root

        root = collection_root(model)
        if root not in self._files:
            return
        key = self._key(root)
        self._confirmed.setdefault(root, set()).update(key(value) for value in ids)

    def files(self) -> dict[tuple[str, str], tuple[str, list[Any]]]:
        """The files to delete, by database and bucket (their logical names): the model's name, and the ids.

        In a transaction, those of every document noted (the transaction deletes them all, or
        none); without one, those of the documents found deleted.
        """
        found: dict[tuple[str, str], tuple[str, list[Any]]] = {}
        seen: set[tuple[str, str, bytes]] = set()
        for root, documents in self._files.items():
            confirmed = self._confirmed.get(root, set())
            for key, owned in documents.items():
                if not self.transaction and key not in confirmed:
                    continue
                for rule, value in owned:
                    holder = rule.holder()
                    assert rule.bucket is not None
                    database = self._repository(holder if holder is not None else root).collection.database.name
                    place = (database, rule.bucket)
                    marked = (database, rule.bucket, _core.encode({"_id": value}))
                    if marked in seen:
                        continue
                    seen.add(marked)
                    found.setdefault(place, (holder.__name__ if holder is not None else root.__name__, []))[1].append(
                        value
                    )
        return found

    def left(self, error: BaseException) -> None:
        """Reports the files of the documents noted as deleted left behind, ``error`` having stopped their delete."""
        _report_left(self.client, self.files(), error)

    async def delete_files(self) -> None:
        """Deletes the files of the documents deleted, once the delete is applied.

        In a transaction, as it commits (:meth:`Session._on_commit`); otherwise now. The
        delete applied: a failure to delete a file leaves it behind, and is reported with a
        ``gridfs.files_left`` event rather than raised. A commit whose outcome stays unknown
        deletes none, and reports them so too (the delete may have been applied).
        """
        found = self.files()
        if not found:
            return
        session = self.session
        if session is not None and session.in_transaction:
            client = self.client
            session._on_commit(
                lambda: delete_files(client, found),
                lambda error, unknown: _report_left(client, found, error, unknown=unknown),
            )
            return
        await delete_files(self.client, found)

    async def write(self) -> None:
        """Sends the writes of the rules, in order: level by level, as planned.

        Without a transaction, a cascade's delete keeps a document that no longer refers to what
        is deleted: what it deleted is read after it, and the writes of the levels below apply the
        rules of those only (the documents kept keep what refers to them). The writes of a kept
        document wait, and are sent when a later cascade deletes it after all.
        """
        for write in self.writes:
            await self._send(write, write.ids)
        if self._updated:
            await self._read_updated()

    async def _send(self, write: _Write, ids: Sequence[Any]) -> None:
        """Sends ``write`` for the documents of ``ids`` that were not kept; those kept wait."""
        from bsonic.indexes import collection_root

        root = collection_root(write.deleted)
        out = self._kept.get(root)
        sending = ids
        if out:
            key = self._key(root)
            waiting = self._waiting.setdefault(root, {})
            sending = []
            for value in ids:
                marked = key(value)
                if marked in out:
                    waiting.setdefault(marked, []).append((write, value))
                else:
                    sending.append(value)
        if sending:
            sent = await (write.send if sending is write.ids else write.make(sending))()
            if write.counts is not None:
                budget, rule, holder = write.counts
                self._count(budget, sent if isinstance(sent, int) else 0, rule, holder, write.deleted)
        if write.children is not None:
            # What the cascade was to delete: those still there are kept (also when its write was
            # skipped), and those gone are not, though a write before kept them.
            repository, found = write.children
            gone = await _gone(repository, found)
            self.confirm(repository.model_class, gone)
            child = collection_root(repository.model_class)
            key = self._key(child)
            left = {key(value) for value in gone}
            self._removed.setdefault(child, set()).update(left)
            marked = self._kept.setdefault(child, set())
            freed = marked & left
            marked -= left
            marked.update(key(value) for value in found if key(value) not in left)
            if freed:
                await self._release(child, freed)

    async def _release(self, root: type, freed: set[bytes]) -> None:
        """Sends the writes that waited for the documents of ``root`` with ``freed`` ids, which a cascade deleted."""
        waiting = self._waiting.get(root, {})
        grouped: dict[int, list[Any]] = {}
        for marked in freed:
            for write, value in waiting.pop(marked, ()):
                grouped.setdefault(id(write), []).append(value)
        for write in self.writes:  # in the order planned
            ids = grouped.get(id(write))
            if ids:
                await self._send(write, ids)

    def _key(self, root: type) -> Callable[[Any], bytes]:
        """What tells the ids of the documents of ``root``'s collection apart (as :meth:`deleting` keys them)."""
        id_path = self._repository(root)._id_path
        return lambda value: _core.encode({"_id": id_path._encode(value)})

    async def check_denies(self) -> None:
        """Refuses the delete while a document holds a reference whose field says ``"deny"``.

        In a transaction that bsonic opened, after the writes, which its reads see (what the delete
        deletes is gone); otherwise (:attr:`ahead`) before anything is written, leaving out what
        the delete deletes.

        Raises:
            ReferencedError: A document refers to what the delete deletes.
        """
        from bsonic.expressions import and_
        from bsonic.indexes import collection_root

        for deny in self.denies:
            rule, repository, condition = deny.rule, deny.repository, deny.condition
            excluded = self.deleted.get(collection_root(repository.model_class)) if self.ahead else None
            few = excluded is not None and 0 < len(excluded) <= _CHUNK
            if few:
                condition = and_(condition, repository._id_path.not_in(list(excluded.values())))
            query = stored(repository, condition)
            if not self.transaction:
                query = query.read_preference("primary")
            refers = await (self._refers_besides(query, excluded) if excluded and not few else query.exists())
            if refers:
                via = "it" if deny.depth == 0 else f"{with_article(deny.deleted.__name__)} that it deletes in cascade"
                holder = rule.holder()
                self.refused = deny.tag
                raise ReferencedError(
                    f"{deny.method}() of {_a(deny.model)}: {rule.where} refers to {via}, and declares "
                    f"on_delete='deny', so nothing was deleted: delete or change the "
                    f"{holder.__name__ if holder is not None else ''} documents that refer to it first",
                    model=holder,
                    field=rule.field,
                    target=deny.deleted,
                )

    async def _refers_besides(self, query: Query[Any], excluded: dict[bytes, Any]) -> bool:
        """Whether ``query`` finds a document that the delete does not delete itself (not in ``excluded``).

        A ``$nin`` of what the delete deletes, in every check of every rule and level, would grow
        with the square of a cascade's size: past a thousand ids, the ids that the check's
        condition finds are read instead, batch by batch, until one is not among them. Those it
        reads hold a reference to the documents of this check, so a delete reads each at most
        once for each check of its rules, as many as their references. A stored ``_id`` that
        does not fit the model's id type is no id that the delete read: it refuses the delete.
        """
        from bsonic.indexes import collection_root
        from bsonic.query import _value_kind_of

        repository = query._repository
        kind = _value_kind_of(repository._id_path._type())
        key = self._key(collection_root(repository.model_class))
        errors: list[tuple[str, str]] = []
        async with query._raw_cursor(projection={"_id": 1}, batch_size=_CHUNK + 1) as raw:
            async for batch in raw:
                for data in batch.documents():
                    found = _core.decode_fields(data, lambda _: kind, errors)
                    if errors or key(found.get("_id")) not in excluded:
                        return True
        return False


async def run_after_besides(applying: Applying, raised: BaseException) -> None:
    """Runs the ``after_*`` hooks of :meth:`Applying.run_after` while ``raised`` is raised: a note tells of theirs."""
    try:
        await applying.run_after()
    except Exception as error:  # noqa: BLE001 - told by a note of the error raised already
        raised.add_note(
            f"An after_* hook of a document that the delete rules reached raised too ({type(error).__name__}: {error})"
        )


async def delete_files(client: Client, found: dict[tuple[str, str], tuple[str, list[Any]]]) -> None:
    """Deletes the GridFS files of deleted documents (:meth:`Applying.files`), each bucket's in batches.

    The documents are gone: a failure leaves the files of the bucket it reached behind, as
    garbage for a cleanup to find, and a ``gridfs.files_left`` event (a warning) says how many,
    never their ids. A cancellation leaves those of that bucket and of the buckets after it, each
    reported so, then is raised.
    """
    buckets = list(found.items())
    for index, ((database, bucket), (model, ids)) in enumerate(buckets):
        name = client._physical_name(bucket)
        gridfs = client.database(database).gridfs(name, id_type=object)
        try:
            await gridfs._delete_ids(ids)
        except Exception as error:  # noqa: BLE001 - reported: the delete was applied
            _files_left(client, model, database, name, len(ids), error)
        except asyncio.CancelledError as error:
            _report_left(client, dict(buckets[index:]), error)
            raise


def _report_left(
    client: Client,
    found: dict[tuple[str, str], tuple[str, list[Any]]],
    error: BaseException,
    *,
    unknown: bool = False,
) -> None:
    """Reports the files of ``found`` (:meth:`Applying.files`) left behind, ``error`` having stopped their delete.

    ``unknown``: ``error`` ended the commit of the delete's transaction without saying whether it
    was applied.
    """
    for (database, bucket), (model, ids) in found.items():
        _files_left(client, model, database, client._physical_name(bucket), len(ids), error, unknown=unknown)


def _files_left(
    client: Client,
    model: str,
    database: str,
    bucket: str,
    count: int,
    error: BaseException,
    *,
    unknown: bool = False,
) -> None:
    events = client.events
    if not events.wants(EventKind.GRIDFS_FILES_LEFT):
        return
    reason = "cancelled" if isinstance(error, asyncio.CancelledError) else type(error).__name__
    if unknown:
        what = (
            f"a delete of {model} documents may have been applied (the outcome of its transaction's commit is "
            f"unknown), and up to {count} files they owned in the GridFS bucket {bucket} were not deleted ({reason}): "
            "if it was applied, a cleanup of the bucket's files that no document names finds them"
        )
    else:
        what = (
            f"a delete of {model} documents was applied, and up to {count} files they owned in the GridFS bucket "
            f"{bucket} were left behind ({reason}): a cleanup of the bucket's files that no document names finds them"
        )
    events.emit(
        EventKind.GRIDFS_FILES_LEFT,
        what,
        {"model": model, "database": database, "bucket": bucket, "files": count, "error": reason},
    )


def _a(model: type) -> str:
    return with_article(model.__name__)


# ---- the deletes -------------------------------------------------------------------------------


def _standalone(method: str, model: type, rules: Sequence[Rule], error: UnsupportedTopologyError) -> Exception:
    from bsonic.session import _derived

    return _derived(
        UnsupportedTopologyError,
        f"{method}() of {_a(model)}: {describe(rules)}, and its rules run in a transaction with the "
        "delete, which a standalone server does not have: run a replica set (a single-node one will do), or say "
        "atomic=False to apply them without a transaction (a failure part way leaves what was written), or "
        f"rules=False to delete without them ({error.message or error})",
        error,
    )


async def _transaction[R](
    repository: Repository[Any],
    method: str,
    model: type,
    rules: Sequence[Rule],
    attempt: Callable[[Session], Awaitable[R]],
) -> R:
    """Runs ``attempt`` in a transaction of the repository's session (or a new one), retried as transactions are."""
    session = repository.session
    try:
        if session is not None:
            return await session.run_transaction(attempt)
        return await repository.client.run_transaction(attempt)
    except UnsupportedTopologyError as error:
        raise _standalone(method, model, rules, error) from error


def _inside(repository: Repository[Any], session: Session) -> Repository[Any]:
    return repository if repository.session is session else repository._within(session)


async def delete_one(
    repository: Repository[Any],
    planned: _Prepared,
    rules: Sequence[Rule],
    *,
    atomic: bool,
    returning: bool = True,
    max_cascade: int | None = MAX_CASCADE,
) -> tuple[bytes | bool | None, _Prepared, Applying | None]:
    """The delete of one document (``repository._plan_delete``) with its rules.

    Returns its document as it was (``None``: gone, or its condition does not hold), the write,
    and what applied the rules, whose ``after_*`` hooks of the documents they reached
    (``hooks=True``) the caller runs (:meth:`Applying.run_after`) after the document's own;
    ``returning=False`` sends ``deleteOne``, and returns whether it deleted the document.

    Its ``before_delete`` hooks run once, before the delete is sent (in the transaction's first
    attempt, after a standalone server refused it).
    """
    from bsonic.repository import _remember, _remove, _sending, _unknown_outcome

    client = repository.client
    instance = planned.instance
    prepared: _Prepared | None = None
    skip = repository._skip
    applied: Applying | None = None  # the last attempt's
    owns = any(rule.action == "files" for rule in rules)

    async def prepare() -> _Prepared:
        nonlocal prepared
        if prepared is None:
            write = await repository._prepare_delete(planned)
            assert write.filter is not None
            if returning or owns:  # (findAndModify: a model that owns files reads their ids with it)
                await repository._check_shard_key(write.filter, "delete", instance=instance is not None)
            prepared = write
        return prepared

    async def attempt(session: Session) -> bytes | bool | None:
        nonlocal applied
        write = await prepare()
        assert write.filter is not None
        applying = applied = Applying(client, session, "delete", write.cls, skip=skip)
        data = await _remove(
            _inside(repository, session).collection, write.filter, returning, applying.projection(write.cls)
        )
        if not data:
            return data  # gone, or its version or condition does not hold: the caller reads why
        if isinstance(data, bytes):
            applying.own(write.cls, [data])
        await applying.plan(write.cls, [write.id_value], max_cascade=max_cascade)
        await applying.write()
        await applying.check_denies()
        await applying.delete_files()  # as the transaction commits
        return data if returning else True

    session = repository.session
    if session is not None and session.in_transaction:  # the application's: checked before anything is sent
        write = await prepare()
        assert write.filter is not None
        applying = Applying(client, session, "delete", write.cls, ahead=True, skip=skip)
        try:
            await applying.plan(write.cls, [write.id_value], max_cascade=max_cascade)
            await applying.check_denies()
        except ReferencedError:
            if await repository.collection._find_one_raw(write.filter, projection={"_id": 1}) is None:
                return (None if returning else False), write, None  # gone, or its condition does not hold
            raise
        with _sending(write, "delete"):
            data = await _remove(repository.collection, write.filter, returning, applying.projection(write.cls))
        if data:
            if isinstance(data, bytes):
                applying.own(write.cls, [data])
            await applying.write()
            await applying.delete_files()  # as the application's transaction commits
        return (data if returning or not data else True), write, (applying if data else None)
    if not atomic or files_only(rules):  # (files alone: deleted after the delete, which needs no transaction)
        write = await prepare()
        assert write.filter is not None
        write.rules_after = True  # an unknown outcome leaves them to the delete that finds it applied
        applying = Applying(client, session, "delete", write.cls, skip=skip)
        await applying.plan(write.cls, [write.id_value], max_cascade=max_cascade)
        await applying.check_denies()
        with _sending(write, "delete"):
            data = await _remove(repository.collection, write.filter, returning, applying.projection(write.cls))
        if data:
            if isinstance(data, bytes):
                applying.own(write.cls, [data])
            try:
                await _write_after(applying, f"the {write.cls.__name__} document was deleted")
            finally:
                await applying.delete_files()  # (those of the documents found deleted)
        return (data if returning or not data else True), write, (applying if data else None)
    sent = False  # the attempt sent everything, and its commit may have been sent

    async def run(session: Session) -> bytes | bool | None:
        nonlocal sent
        sent = False
        data = await attempt(session)
        sent = True
        return data

    try:
        data = await _transaction(repository, "delete", planned.cls, rules, run)
    except WriteOutcomeUnknownError as error:
        if prepared is None or not sent or instance is None:
            raise
        _remember(prepared)  # its next write settles it: a document gone was deleted, with its rules
        raise _unknown_outcome(prepared, "delete", error) from error
    except asyncio.CancelledError:
        if prepared is not None and sent and instance is not None:
            # Cancelled once its commit may have been sent: the core finishes that commit on its
            # own, and the read that settles the instance's delete waits for it (as _sending marks it).
            _remember(prepared, cancelled=True)
        raise
    assert prepared is not None
    return data, prepared, (applied if data else None)


async def delete_many(
    repository: Repository[Any],
    filter: Condition | bool,
    rules: Sequence[Rule],
    *,
    atomic: bool,
    method: str,
    max_cascade: int | None = MAX_CASCADE,
    hint: str | dict[str, Any] | None = None,
    collation: Any = None,
    comment: str | None = None,
) -> int:
    """Deletes every document that meets ``filter`` with its rules, and returns how many: their ids are read first."""
    from bsonic.expressions import and_

    client = repository.client
    model = repository.model_class
    skip = repository._skip
    if repository._timeseries is not None:
        repository._refuse_timeseries_delete_many(method, rules, atomic=atomic)

    def query(of: Repository[Any], condition: Condition | bool) -> Any:
        found = stored(of, condition)
        if hint is not None:
            found = found.hint(hint)
        if collation is not None:
            found = found.collation(collation)
        if comment is not None:
            found = found.comment(comment)
        return found

    applied: Applying | None = None  # the last attempt's

    async def attempt(session: Session) -> int:
        nonlocal applied
        inside = _inside(repository, session)
        applying = applied = Applying(client, session, method, model, skip=skip)
        ids = await applying.read_ids(query(inside, filter), confirmed=True)
        if not ids:
            return 0
        count = await inside._send_delete_many(
            inside._plan_delete_many(filter), hint=hint, collation=collation, comment=comment
        )
        await applying.plan(model, ids, max_cascade=max_cascade)
        await applying.write()
        await applying.check_denies()
        await applying.delete_files()  # as the transaction commits
        return count

    session = repository.session
    if session is not None and session.in_transaction:  # the application's: checked before anything is sent
        applying = Applying(client, session, method, model, ahead=True, skip=skip)
        ids = await applying.read_ids(query(repository, filter), confirmed=True)
        if not ids:
            return 0
        await applying.plan(model, ids, max_cascade=max_cascade)
        await applying.check_denies()
        count = await repository._send_delete_many(
            repository._plan_delete_many(filter), hint=hint, collation=collation, comment=comment
        )
        await applying.write()
        await applying.delete_files()  # as the application's transaction commits
        await applying.run_after()
        return count
    if atomic and not files_only(rules):  # (files alone: deleted after the delete, which needs no transaction)
        count = await _transaction(repository, method, model, rules, attempt)
        if applied is not None:
            await applied.run_after()  # once it committed
        return count
    applying = Applying(client, session, method, model, skip=skip)
    ids = await applying.read_ids(query(repository, filter).read_preference("primary"), confirmed=False)
    if not ids:
        return 0
    first = applying  # what was read: the files of the documents it deleted
    await applying.plan(model, ids, max_cascade=max_cascade)
    await applying.check_denies()
    count = 0
    files = files_only(rules)  # (the default then: no transaction needed, and no reference to tell of)
    sent: list[Any] = []
    for part in _chunks(ids):  # what was read, and still meets the filter
        write = repository._plan_delete_many(and_(filter, repository._id_path.is_in(part)))
        sent.extend(part)
        try:
            count += await repository._send_delete_many(write, hint=hint, collation=collation, comment=comment)
        except (WriteOutcomeUnknownError, WriteConcernError, asyncio.CancelledError) as error:
            # Sent, applied or perhaps applied: the documents may be gone, and nothing will apply their rules.
            before = f", nor those of the {count} deleted before" if count else ""
            if files:
                error.add_note(
                    f"The delete of {len(part)} {model.__name__} documents {_outcome(error)}: the files of the "
                    "documents it deleted are deleted, or a gridfs.files_left event says how many were left"
                )
            else:
                error.add_note(
                    f"atomic=False: the delete of {len(part)} {model.__name__} documents {_outcome(error)}, and the "
                    f"delete rules of their references were not applied{before}: the references to them may remain. "
                    "A delete again with the same filter deletes those still there, and applies their "
                    "rules; the rules of those already gone are left to apply by hand (delete with atomic=True on a "
                    "replica set, whose transaction applies them with the delete or not at all)"
                )
            await _files_of_failed(first, repository, sent, error)
            raise
        except Exception as error:
            if count and not files:
                error.add_note(
                    f"atomic=False: {count} {model.__name__} documents were deleted before this failed, and the delete "
                    "rules of their references were not applied: the references to them remain (a delete again with "
                    "the same filter deletes the rest only, and applies the rules of those)"
                )
            elif count:
                error.add_note(
                    f"{count} {model.__name__} documents were deleted before this failed, with their files (a delete "
                    "again with the same filter deletes the rest)"
                )
            await _files_of_failed(first, repository, sent, error)
            raise
    if count < len(ids):  # some changed since they were read and were kept: only the rules of those it deleted
        gone: list[Any] | None = None
        try:
            gone = await _gone(repository, ids)
            first.confirm(model, gone)
            # (The before_* hooks of what the first plan read ran then, and do not run again.)
            applying = Applying(client, session, method, model, skip=skip, earlier=first, gone=True)
            # (No bound: the plan before the delete counted the cascades of every id read, these among them.)
            await applying.plan(model, gone)
        except (Exception, asyncio.CancelledError) as error:
            if gone is not None and not isinstance(error, asyncio.CancelledError):
                await first.delete_files()  # (those of the documents found deleted)
            else:  # cancelled, or which were deleted is not known: their files are reported left
                if gone is None:
                    first.confirm(model, ids)
                first.left(error)
            if count and not files:
                error.add_note(
                    f"atomic=False: {count} {model.__name__} documents were deleted, and the delete rules of their "
                    "references were not applied: the references to them remain (a delete again with the same "
                    "filter finds nothing to delete)"
                )
            elif count:
                error.add_note(
                    f"{count} {model.__name__} documents were deleted before this failed: their files were deleted, "
                    "or a gridfs.files_left event says how many were left"
                )
            raise
    else:
        first.confirm(model, ids)
    try:
        await _write_after(applying, f"{count} {model.__name__} documents were deleted")
    finally:
        try:
            await first.delete_files()  # (those of the documents found deleted)
        except asyncio.CancelledError as error:
            if applying is not first:
                applying.left(error)
            raise
        if applying is not first:
            await applying.delete_files()
    await applying.run_after()
    return count


async def _files_of_failed(
    applying: Applying, repository: Repository[Any], sent: Sequence[Any], error: BaseException
) -> None:
    """Deletes the files of the documents a delete without a transaction deleted before ``error`` stopped it.

    The documents of ``sent`` that are gone are read, and their files deleted, as a delete that
    went through deletes them. Cancelled, it reads nothing: the files of every document it sent a
    delete of are reported left (a ``gridfs.files_left`` event), as a cleanup's to find. A failure
    to read is reported the same way, and the error raised stays the delete's.
    """
    model = repository.model_class
    if not applying.owned(model) or not sent:
        return
    if not isinstance(error, asyncio.CancelledError):
        try:
            applying.confirm(model, await _gone(repository, sent))
        except (Exception, asyncio.CancelledError) as problem:  # reported with the files
            applying.confirm(model, sent)
            applying.left(problem)
            if isinstance(problem, asyncio.CancelledError):
                raise
            return
        await applying.delete_files()
        return
    applying.confirm(model, sent)
    applying.left(error)


async def _gone(repository: Repository[Any], ids: Sequence[Any]) -> list[Any]:
    """Those of ``ids`` that no document of the repository's collection has now (read on the primary).

    The ``"deny"`` rules were checked for every id read: a plan of those gone needs no check again.
    """
    from bsonic.indexes import collection_root

    root = collection_root(repository.model_class)
    session = repository.session
    of = session.model(root) if session is not None else repository.client.model(root)
    id_path = of._id_path

    def key(value: Any) -> bytes:
        return _core.encode({"_id": id_path._encode(value)})

    kept: set[bytes] = set()
    for part in _chunks(ids):
        found = await stored(of, id_path.is_in(part)).read_preference("primary").ids()
        kept.update(key(value) for value in found)
    return [value for value in ids if key(value) not in kept]


async def find_one_and_delete(
    repository: Repository[Any],
    filter: Condition | bool,
    sort: Any,
    rules: Sequence[Rule],
    *,
    atomic: bool,
    max_cascade: int | None = MAX_CASCADE,
) -> bytes | None:
    """Deletes the first document that meets ``filter`` (in ``sort`` order) with its rules: its bytes, or ``None``."""
    from bsonic.expressions import _condition, and_, compile_filter
    from bsonic.repository import _sort

    client = repository.client
    model = repository.model_class
    method = "find_one_and_delete"

    def compiled(of: Repository[Any], condition: Condition | bool) -> dict[str, Any]:
        return of._scoped(compile_filter(_condition(condition), model))

    await repository._check_shard_key(compiled(repository, filter), method)
    order = _sort(sort, model)
    skip = repository._skip
    applied: Applying | None = None  # the last attempt's

    async def attempt(session: Session) -> bytes | None:
        nonlocal applied
        applied = None
        inside = _inside(repository, session)
        data = await inside.collection._find_and_modify_raw(compiled(inside, filter), sort=order)
        if data is None:
            return None
        applying = applied = Applying(client, session, method, model, skip=skip)
        applying.own(model, [data])
        await applying.plan(model, [_id_of(repository, data)], max_cascade=max_cascade)
        await applying.write()
        await applying.check_denies()
        await applying.delete_files()  # as the transaction commits
        return data

    session = repository.session
    users = session is not None and session.in_transaction  # the application's: checked before anything is sent
    if atomic and not users and not files_only(rules):
        data = await _transaction(repository, method, model, rules, attempt)
        if applied is not None:
            await applied.run_after()  # once it committed
        return data
    first = await repository.collection._find_one_raw(
        compiled(repository, filter), projection={"_id": 1}, sort=order, read_preference=repository._primary()
    )
    if first is None:
        return None
    found = _id_of(repository, first)
    applying = Applying(client, session, method, model, ahead=users, skip=skip)
    await applying.plan(model, [found], max_cascade=max_cascade)
    await applying.check_denies()
    try:
        data = await repository.collection._find_and_modify_raw(
            compiled(repository, and_(filter, repository._id_path == found)), sort=order
        )
    except (WriteOutcomeUnknownError, WriteConcernError, asyncio.CancelledError) as error:
        if not users:  # (in the application's transaction, an unknown outcome is its commit's to settle)
            # An ObjectId is shown: it is never personal data, unlike an id an application chose
            # (an email address), which the note leaves out as bsonic's messages do.
            which = f"with the id {found!r}" if isinstance(found, ObjectId) else "that the filter and sort selected"
            error.add_note(
                f"atomic=False: the delete of the {model.__name__} document {which} {_outcome(error)}, "
                "and its delete rules were not applied: the references to it may remain, and "
                "find_one_and_delete() again finds another document; delete it by its id (which applies the rules "
                "if it is still there) or apply them by hand (delete with atomic=True on a replica set, whose "
                "transaction applies them with the delete or not at all)"
            )
        raise
    if data is not None:  # (None: changed since it was read, and no longer meets the filter)
        applying.own(model, [data])
        if users:
            await applying.write()
            await applying.delete_files()  # as the application's transaction commits
        else:
            try:
                await _write_after(applying, f"the {model.__name__} document was deleted")
            finally:
                await applying.delete_files()
        await applying.run_after()
    return data


def _outcome(error: BaseException) -> str:
    """What a delete that raised ``error`` did: applied, or perhaps."""
    if isinstance(error, WriteConcernError):
        return "was applied (not acknowledged as the write concern asks)"
    if isinstance(error, asyncio.CancelledError):
        return "may have been applied (it was cancelled once sent)"
    return "may have been applied (its outcome is unknown)"


async def _write_after(applying: Applying, deleted: str) -> None:
    """Applies the rules of a delete sent without a transaction (``atomic=False``), after it.

    A rule's write that fails then leaves the documents deleted and the rules partly applied: its
    error says so, since a delete sent again finds nothing to delete (or apply the rules of).
    """
    try:
        await applying.write()
    except Exception as error:
        error.add_note(
            f"atomic=False: {deleted}, and its delete rules were not all applied (the references to it may "
            "remain); apply what is left by hand, or delete with atomic=True on a replica set"
        )
        raise


def _id_of(repository: Repository[Any], data: bytes) -> Any:
    """The ``_id`` of a document, decoded with the model's id type (as ``Query.ids()`` reads it)."""
    from bsonic.query import _not_fitting, _value_kind_of

    model = repository.model_class
    kind = _value_kind_of(repository._id_path._type())
    errors: list[tuple[str, str]] = []
    only = _core.encode({"_id": _core.RawDocument(data)["_id"]})  # the id alone: the other fields stay unread
    found = _core.decode_fields(only, lambda _: kind, errors)
    if errors:
        raise _not_fitting(model, repository._id_name, f"the _id of {with_article(model.__name__)} document", errors)
    return found.get("_id")
