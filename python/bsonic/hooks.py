"""Client-level lifecycle hooks: hooks of a client that run around the writes and reads of models.

A model's own hooks are its methods (:func:`bsonic.before_save` and the other decorators). A
client's hooks run for one model (and its subclasses) or for every model, without touching the
model classes: auditing, cache eviction, outbox writes and metrics per model are concerns of the
application, not of each model. A hook's class may be a mixin that models inherit (``Auditable``):
it runs for every model that inherits it::

    @client.hook("after_save", User)
    async def audit(user: User, context: bsonic.HookContext) -> None:
        await audit_log.record(context.operation, user.id)


    @client.hook("after_delete")  # every model
    def evict(instance: Any, context: bsonic.HookContext) -> None:
        cache.pop((context.model.__name__, instance.id), None)

They have the same points and triggers as the model's hooks, and run after them: the writes of
instances (``create``, ``put``, ``save``, ``update``, ``delete``, batches and transactions) and,
for ``after_load``, every instance a read builds or refills. Writes by id or filter run none.
"""

from __future__ import annotations

import inspect
import threading
import weakref
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal, cast

from bsonic import _delete_rules
from bsonic.session import Session  # noqa: TC001 - typing.get_type_hints() reads it (#533)

if TYPE_CHECKING:
    from collections.abc import Callable

    from bsonic.client import Client

__all__ = ["HOOK_POINTS", "ClientHook", "HookContext", "HookOperation", "HookPoint"]

#: Where a lifecycle hook runs: the names of the model decorators (``@bsonic.before_save``, ...).
type HookPoint = Literal[
    "before_save", "after_save", "before_update", "after_update", "before_delete", "after_delete", "after_load"
]

#: The hook points, in the order the guides list them.
HOOK_POINTS: Final[tuple[HookPoint, ...]] = (
    "before_save",
    "after_save",
    "before_update",
    "after_update",
    "before_delete",
    "after_delete",
    "after_load",
)

#: What the operation a client hook runs around does (``"load"``: a read built or refilled the instance).
type HookOperation = Literal["create", "put", "save", "update", "delete", "load"]


@dataclass(frozen=True, slots=True)
class HookContext:
    """What a client-level lifecycle hook (:meth:`Client.hook() <bsonic.Client.hook>`) is told of the operation.

    Attributes:
        operation: What the write does: ``"create"`` (also ``save()`` of a new instance, which
            creates it), ``"put"``, ``"save"``, ``"update"`` or ``"delete"``, the same in a batch
            or a transaction; ``"load"`` for ``after_load`` hooks.
        model: The model class of the repository that runs the operation (``type(instance)`` is the
            instance's own class, a subclass of it for a polymorphic model), or for ``after_load``
            the model an aggregation reads its results into (``into(Stat)``).
        client: The client.
        session: The session the operation runs in: that of a repository from
            ``session.model(User)``, so that a hook can write in the same session (and in its
            transaction). ``None`` outside one, and for the writes of a batch writer or of a
            ``client.transaction()`` block, whose hooks run before and after it sends them.
    """

    operation: HookOperation
    model: type
    client: Client
    session: Session | None = None


#: A client hook of instances of ``M``: a function of ``(instance, context)``, sync or async.
type ClientHook[M] = Callable[[M, HookContext], object]


@dataclass(frozen=True, slots=True)
class _Hook:
    """A registered client hook: its function, the name ``without_hooks()`` knows it by, and its target."""

    point: HookPoint
    function: Callable[[Any, HookContext], Any]
    name: str
    #: The class whose models it runs for (a model class, its subclasses too, or a mixin: the models
    #: that inherit it), or ``None``: every model.
    model: type | None


class _ClientHooks:
    """The lifecycle hooks of a client, shared by every repository of the client.

    ``points`` names the points that have hooks, so that a write checks one set when a client has
    none. The hooks that apply to a class are found once per point and class, and found again
    after hooks are added or removed; whether hooks reach the reads of a repository also after a
    model class is created (a subclass that inherits a hook's mixin). Adding or removing a hook
    replaces the tuples and the cache as a whole (under a lock), so that a write running meanwhile
    sees the hooks before or after the change, never part of it.

    The caches hold their classes by weak references, so that a model class made in a function (a
    test's, a plugin's) is collected once nothing else holds it: its entries go with it.
    """

    __slots__ = ("_lock", "_matches", "_reaches", "hooks", "points")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.hooks: tuple[_Hook, ...] = ()
        #: The points that have at least one hook.
        self.points: frozenset[str] = frozenset()
        #: The hooks of a point that run for a class (``weakref.ref(cls)``: a live reference equals,
        #: and hashes as, any other of the same class).
        self._matches: dict[tuple[str, weakref.ref[type]], tuple[_Hook, ...]] = {}
        #: Whether hooks of a point reach the reads of a model, and the token of the model classes
        #: that existed when that was found (``bsonic._delete_rules._generation``).
        self._reaches: dict[tuple[str, weakref.ref[type]], tuple[object, bool]] = {}

    def add(self, hook: _Hook) -> Callable[[], None]:
        """Registers ``hook``, and returns the function that removes it (removing it twice does nothing)."""
        with self._lock:
            self._replace((*self.hooks, hook))

        def remove() -> None:
            with self._lock:
                if any(entry is hook for entry in self.hooks):
                    self._replace(tuple(entry for entry in self.hooks if entry is not hook))

        return remove

    def _replace(self, hooks: tuple[_Hook, ...]) -> None:
        # The cache last: a lookup that takes the new cache finds the new hooks, and one that took
        # the old cache stores what it finds there, which is dropped.
        self.hooks = hooks
        self.points = frozenset(hook.point for hook in hooks)
        self._matches = {}
        self._reaches = {}

    def matching(self, point: str, cls: type) -> tuple[_Hook, ...]:
        """The hooks of ``point`` that run for instances of ``cls``, in the order they were registered."""
        matches = self._matches
        found = matches.get((point, _ref(cls)))
        if found is None:
            from bsonic.models import _Persistence

            # Hooks run for models: not for the documents or pydantic classes that a projection
            # reads into, even those that inherit a hook's mixin.
            found = (
                tuple(
                    hook
                    for hook in self.hooks
                    if hook.point == point and (hook.model is None or issubclass(cls, hook.model))
                )
                if issubclass(cls, _Persistence)
                else ()
            )
            _store(matches, point, cls, found)
        return found

    def reaches(self, point: str, model: type) -> bool:
        """Whether hooks of ``point`` may run on what a repository of ``model`` reads (it, or its subclasses)."""
        generation = _delete_rules._generation  # read first: a class created meanwhile makes the answer stale
        reaches = self._reaches
        found = reaches.get((point, _ref(model)))
        if found is None or found[0] is not generation:
            from bsonic._schema import subclasses

            hierarchy = (model, *subclasses(model))
            found = (
                generation,
                any(
                    hook.point == point
                    and (hook.model is None or any(issubclass(klass, hook.model) for klass in hierarchy))
                    for hook in self.hooks
                ),
            )
            _store(reaches, point, model, found)
        return found[1]


#: The weak reference of a class: CPython hands out the one a class already has, without a callback.
_ref: Final = weakref.ref


def _store[V](cache: dict[tuple[str, weakref.ref[type]], V], point: str, cls: type, value: V) -> None:
    """Caches ``value`` for ``point`` and ``cls`` in ``cache``, until the class is collected.

    The key's reference has a callback that removes the entry from this cache (a dead reference
    equals only itself, and keeps the hash it had). The callback holds the cache, never the
    registry: a cache that hooks replaced meanwhile is dropped with its entries.
    """

    def forget(dead: weakref.ref[type]) -> None:
        cache.pop((point, dead), None)

    cache[(point, _ref(cls, forget))] = value


def check_target(point: object, model: object, name: object) -> None:
    """Refuses a point, a class or a name that :meth:`Client.hook` does not take.

    Raises:
        ValueError: ``point`` is no hook point, or ``name`` is an empty string.
        TypeError: ``model`` is no class, or one that no model can inherit or ``issubclass()`` cannot
            test (a final class that is no model, a protocol that is not ``runtime_checkable``), or
            ``name`` is no string.
    """
    if point not in HOOK_POINTS:
        raise ValueError(f"client.hook({point!r}): unknown hook point; use one of {', '.join(HOOK_POINTS)}")
    if model is not None:
        _check_class(point, model)
    if name is not None and (not isinstance(name, str) or not name):
        raise (TypeError if not isinstance(name, str) else ValueError)(
            f"client.hook({point!r}, ..., name=...): name takes a non-empty string, got {name!r}"
        )


#: ``Py_TPFLAGS_BASETYPE``: the class can be subclassed (``bool``, ``NoneType`` and ``@final`` classes of C cannot).
_BASETYPE: Final = 1 << 10


def _check_class(point: object, model: object) -> None:
    """Refuses a target of :meth:`Client.hook` that is no class, or a class whose hooks would never run."""
    from bsonic.models import _Persistence

    usage = (
        f"client.hook({point!r}, model): model takes a class: a model class (its subclasses too), a mixin that "
        "models inherit (the models that inherit it), or None for every model"
    )
    if not isinstance(model, type):
        raise TypeError(f"{usage}; got {model!r}")
    try:
        issubclass(_Persistence, model)
    except TypeError as error:  # a protocol that is not runtime_checkable, or that has data members
        raise TypeError(
            f"{usage}; {model.__name__} cannot be checked with issubclass() ({error}): make it a plain class "
            "that the models inherit"
        ) from None
    # A final model is a target of its own; a final class that is no model never matches one.
    final = not model.__flags__ & _BASETYPE or getattr(model, "__final__", False) is True
    if final and not issubclass(model, _Persistence):
        raise TypeError(f"{usage}; {model.__name__} is final, so no model inherits it")


def check_hook(point: HookPoint, model: type | None, function: object, name: str | None) -> _Hook:
    """The hook :meth:`Client.hook` registers, checked (its point, model and name too: :func:`check_target`).

    Raises:
        TypeError: ``function`` is not callable, cannot be called with ``(instance, context)`` or
            has no name to take, or an ``after_load`` hook is a coroutine function.
    """
    check_target(point, model, name)
    if not callable(function):
        raise TypeError(
            f"client.hook({point!r}, ...): a hook is a function of (instance, context), sync or async, got {function!r}"
        )
    if name is None:
        name = getattr(function, "__name__", None)
        if not isinstance(name, str):
            raise TypeError(
                f"client.hook({point!r}, ...): {function!r} has no __name__; give it the name that "
                "without_hooks() knows it by: client.hook(..., name='audit')"
            )
    try:
        signature = inspect.signature(function, follow_wrapped=False)  # what is called, not what it wraps
    except (TypeError, ValueError):  # a callable whose signature Python cannot tell: called as it is
        signature = None
    if signature is not None:
        try:
            signature.bind(None, None)
        except TypeError:
            raise TypeError(
                f"client.hook({point!r}, ...): {name} takes {signature}, and a client hook is called with "
                "(instance, context): add the context parameter (def hook(instance, context: bsonic.HookContext)), "
                "or give it a default"
            ) from None
    if point == "after_load" and inspect.iscoroutinefunction(function):
        raise TypeError(
            f"client.hook('after_load', ...): {name} is async, and after_load hooks are synchronous (they run as "
            "documents are read): make it a def, or give the async work a hook of another point"
        )
    return _Hook(point, cast("ClientHook[Any]", function), name, model)
