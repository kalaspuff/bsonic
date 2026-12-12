"""Transactions of model writes: registered in a block, applied together (docs/design/api.md section 7).

::

    async with client.transaction() as tx:
        tx.update(source, Account.balance.decrement(amount), condition=Account.balance >= amount)
        tx.update(target, Account.balance.increment(amount))
        tx.check(fees, Account.status == "active")  # a write: it replaces the version of fees
        tx.create(order)

The block registers writes, and sends nothing: they go in one transaction when it ends without an
exception (or by :meth:`Transaction.commit`). Each is the write of one document that the
repository's method of the same name makes (``update_many`` and ``delete_many``: of every document a
filter matches, and with no hooks), with its hooks, checks, automatic fields and errors:
``before_*`` hooks and model validators run once, in the order of the transaction, as it commits.
When MongoDB aborts the transaction (``TransientTransactionError``: a write conflict, a failover),
bsonic sends the same writes again in a new one, and never runs the block's code again; it retries
for ``timeout`` seconds, as :meth:`Session.run_transaction() <bsonic.Session.run_transaction>` does.

A write whose condition or version does not hold, whose document is gone, or that a unique index
refuses aborts the transaction, and nothing is applied: :class:`~bsonic.errors.TransactionCanceledError`
says what each write did (``.cancellation_reasons``), with the error the same write of one
document raises (``.errors``). Once the transaction committed, every instance it wrote is bound
and holds what the write left it (an updated instance is read in the transaction, after its
writes), and its ``after_*`` hooks run: outside the transaction, with no session in their context,
so that a hook's own write (an audit entry) is a write of its own, and an error a hook raises comes
after the commit. A write that must commit with the others is registered in the block.

The writes go in as few requests as MongoDB allows: on MongoDB 8.0 and later one ``bulkWrite``
command for the writes to each database, before 8.0 the inserts into each collection as one
request and every other write as one of its own, and one read per collection of the updated
instances.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal, Self, override

from bsonic import _core
from bsonic import _delete_rules as _rules
from bsonic._utils import seconds, with_article
from bsonic.batch import (
    _DELETED,
    _FAILED,
    _INSERTED,
    _NOT_SENT,
    _UPDATED,
    _database,
    _matched_nothing,
    _may_match_nothing,
    target_of,
)
from bsonic.concerns import NONE
from bsonic.errors import (
    BsonicError,
    CancellationReason,
    ConditionalCheckFailedError,
    DocumentDecodeError,
    DocumentNotFoundError,
    DuplicateKeyError,
    InvalidResponseError,
    ReferencedError,
    TransactionCanceledError,
    WriteOutcomeUnknownError,
)
from bsonic.expressions import models_of
from bsonic.models import _get, _Persistence
from bsonic.repository import (
    _AFTER_HOOKS,
    _UNCHECKED,
    Repository,
    _after_load,
    _applied_unread,
    _compiled,
    _forget,
    _merge_skips,
    _remember,
    _run_hooks,
    _union_skips,
    _WrittenIds,
)
from bsonic.session import _TRANSACTION_READ_CONCERNS, _TRANSIENT, DEFAULT_TRANSACTION_TIMEOUT

if TYPE_CHECKING:
    from collections.abc import Awaitable, Container, Iterator, Sequence
    from datetime import timedelta
    from types import TracebackType

    from bsonic._core import BulkWriteOutcome
    from bsonic.client import Client
    from bsonic.concerns import WriteConcern
    from bsonic.expressions import Condition, RawPipeline, UpdateAction
    from bsonic.repository import HookSkips, _Prepared
    from bsonic.session import Session, TransactionReadConcern

__all__ = ["Transaction"]

#: What a write of a transaction does: the repository's method of the same name, or a check.
type StepKind = Literal["create", "put", "save", "update", "delete", "check", "update_many", "delete_many"]


@dataclass(slots=True)
class _Step:
    """A write of a transaction as it was registered: checked, but not yet prepared (hooks run at the commit)."""

    kind: StepKind
    repository: Repository[Any]
    target: Any
    condition: Condition | bool | None = None
    #: An update, a delete, a check, or a write by filter, planned when it was registered.
    plan: _Prepared | None = None
    #: A delete applies the delete rules of the references to its documents (ADR 0038).
    rules: bool = True
    #: How many documents its cascades may delete (``None``: no bound; ADR 0046).
    max_cascade: int | None = _rules.MAX_CASCADE

    @property
    def model(self) -> type:
        return type(self.target) if isinstance(self.target, _Persistence) else self.repository.model_class

    @property
    def operation(self) -> str:
        return f"{self.kind} {self.model.__name__}"

    async def prepared(self, queued: Container[int] | None = None) -> _Prepared | None:
        """The write, prepared as its repository prepares it (``None``: a save of an unchanged instance).

        ``queued`` holds the ids of the instances the transaction writes: a reference to one of
        them is to an instance that is written.
        """
        repository = self.repository
        if self.kind == "create":
            return await repository._prepare_create(self.target, "create", queued)
        if self.kind == "put":
            return await repository._prepare_put(self.target, "put", queued)
        if self.kind == "save":
            return await repository._prepare_save(self.target, self.condition, "save", queued)
        assert self.plan is not None
        if self.kind == "update":
            return await repository._prepare_update(self.plan, queued)
        if self.kind == "delete":
            return await repository._prepare_delete(self.plan)
        if self.kind == "update_many" and self.plan.unwritten:
            repository._check_unwritten(self.plan, queued)
        return self.plan  # a check and a write by filter run no hooks


#: The writes that store an instance as it is: a reference to it counts as written (``_prepare``).
_STORES: Final = frozenset({"create", "put", "save"})

#: A prepared write of a transaction: its position among the writes registered, the write as
#: registered, and its request.
type _Planned = tuple[int, _Step, _Prepared]


class Transaction:
    """Writes of model instances, and checks, that MongoDB applies together or not at all.

    Get one from :meth:`Client.transaction() <bsonic.Client.transaction>`, and register writes in
    its ``async with`` block: they are sent, in one transaction, when the block ends without an
    exception (a block that raises sends nothing), or by :meth:`commit`. Registering sends
    nothing: it checks the update actions and conditions, and each method returns the
    transaction, so that calls chain. Hooks, model validators and encodings run as it commits,
    once, in the order the writes were registered.

    A transaction writes each instance once, through the repository that last read or wrote it
    (or ``client.model()`` of its class). Writes by id take the model as ``model=``.

    Example::

        async with client.transaction() as tx:
            tx.update(source, Account.balance.decrement(amount), condition=Account.balance >= amount)
            tx.update(target, Account.balance.increment(amount))
            tx.check(fees, Account.status == "active")
            tx.create(Transfer(source=source.id, target=target.id, amount=amount))

    Transactions need a replica set or a sharded cluster.

    Attributes:
        client: The client.
    """

    def __init__(
        self,
        client: Client,
        *,
        timeout: float | timedelta = DEFAULT_TRANSACTION_TIMEOUT,
        read_concern: TransactionReadConcern = "snapshot",
        write_concern: WriteConcern | None = None,
        max_commit_time: float | timedelta | None = None,
    ) -> None:
        from bsonic.concerns import WriteConcern

        seconds(timeout, "timeout")
        seconds(max_commit_time, "max_commit_time")
        if read_concern not in _TRANSACTION_READ_CONCERNS:
            raise ValueError(
                f"a transaction's read_concern is one of {', '.join(map(repr, _TRANSACTION_READ_CONCERNS))}, "
                f"got {read_concern!r}"
            )
        if write_concern is not None and not isinstance(write_concern, WriteConcern):
            raise TypeError(f"write_concern must be a WriteConcern, got {type(write_concern).__name__}")
        self.client = client
        self._timeout = timeout
        self._read_concern: TransactionReadConcern = read_concern
        self._write_concern = write_concern
        self._max_commit_time = max_commit_time
        self._steps: list[_Step] = []
        self._instances: dict[int, str] = {}  # the id of each instance it writes: the kind of its write
        self._state: Literal["open", "committing", "done"] = "open"
        # The hooks that the writes registered now skip (see `without_hooks`), and the repositories made for them.
        self._skip: HookSkips = None
        self._hookless: dict[Repository[Any], Repository[Any]] = {}

    def __len__(self) -> int:
        return len(self._steps)

    @override
    def __repr__(self) -> str:
        state = {"open": "", "committing": ", committing", "done": ", done"}[self._state]
        return f"<bsonic.Transaction of {len(self._steps)} writes{state}>"

    # ---- registering writes --------------------------------------------------------------------

    def _open(self, method: str) -> None:
        if self._state != "open":
            raise RuntimeError(
                f"tx.{method}(): this transaction was committed already (or is committing); start a new one with "
                "client.transaction()"
            )

    def _repository(self, instance: object, method: str) -> Repository[Any]:
        """The repository that writes ``instance``: the one that last read or wrote it, if of this client.

        Raises:
            TypeError: ``instance`` is not an instance of a model with a collection.
            ValueError: The transaction writes ``instance`` already.
        """
        self._open(method)
        if not isinstance(instance, _Persistence):
            raise TypeError(f"tx.{method}() takes an instance of a model, got {type(instance).__name__}")
        earlier = self._instances.get(id(instance))
        if earlier is not None:
            name = type(instance).__name__
            written = method if earlier == "check" else earlier
            if "check" in (earlier, method) and written in ("save", "update", "delete"):
                # A check is a write of the version: the write it would guard checks the version too.
                raise ValueError(
                    f"tx.{method}(): the transaction writes this {name} instance already (tx.{earlier}()), and writes "
                    f"each instance once: a check is a write of its version, so to guard the instance that "
                    f"tx.{written}() writes, pass the check's condition to it (condition=), which checks the version "
                    "it was read with too"
                )
            raise ValueError(
                f"tx.{method}(): the transaction writes this {name} instance already, and writes each instance once "
                "(combine the changes into one write)"
            )
        bound = _get(instance, "_bsonic_repo")
        if isinstance(bound, Repository) and bound.client is self.client:
            repository = bound._outside()
        else:
            repository = self.client.model(type(instance))
        repository._own(instance, method)
        if self._skip is not None:
            skipping = self._hookless.get(repository)
            if skipping is None:
                skipping = self._hookless[repository] = repository._with_skip(
                    _union_skips(repository._skip, self._skip), bound=False
                )
            return skipping
        return repository

    @contextlib.contextmanager
    def without_hooks(self, *names: str) -> Iterator[None]:
        """The writes registered in the block skip their instances' hooks: all of them, or those named.

        As :meth:`Repository.without_hooks <bsonic.Repository.without_hooks>` does for the
        repository's writes: the ``before_*`` and ``after_*`` hooks do not run as the transaction
        commits, and validators, automatic fields, checks and errors still apply. The block is for
        the writes of many models, so a name that a model has no hook of skips nothing for it. Blocks
        nest and add up; writes registered outside the block run their hooks.

        Example::

            async with client.transaction() as tx:
                tx.create(order)  # its hooks run
                with tx.without_hooks():
                    tx.update(account, Account.balance.decrement(10))  # none do
        """
        if not all(isinstance(name, str) for name in names):
            raise TypeError("without_hooks() takes the names of hook methods (strings), or none for every hook")
        previous, hookless = self._skip, self._hookless
        self._skip, self._hookless = _merge_skips(previous, names), {}
        try:
            yield
        finally:
            self._skip, self._hookless = previous, hookless

    def _target(self, target: Any, model: type[_Persistence] | None, method: str) -> Repository[Any]:
        """The repository that writes ``target``: an instance's, or that of ``model`` for an id."""
        if isinstance(target, _Persistence):
            if model is not None and not isinstance(target, model):
                raise TypeError(
                    f"tx.{method}() of {with_article(type(target).__name__)} instance got model={model.__name__}"
                )
            return self._repository(target, method)
        self._open(method)
        if model is None:
            raise TypeError(
                f"tx.{method}() of an id needs its model: tx.{method}(id, ..., model=Account), or pass the instance"
            )
        if not isinstance(model, type) or not issubclass(model, _Persistence):
            raise TypeError(f"model= takes a model class, got {model!r}")
        return self.client.model(model)

    def _add(self, step: _Step) -> Self:
        if step.repository._timeseries is not None and step.kind != "delete":
            name = step.repository.model_class.__name__
            raise TypeError(
                f"tx.{step.kind}() of {name}: {name}'s collection is a time series collection, and MongoDB takes "
                "no write of one in a transaction but the delete of one document (263): write it outside the "
                "transaction"
            )
        self._steps.append(step)
        if isinstance(step.target, _Persistence):
            self._instances[id(step.target)] = step.kind
        return self

    def create(self, instance: _Persistence, /) -> Self:
        """Registers the creation of the instance's document, as :meth:`Repository.create` makes it.

        Raises:
            TypeError: ``instance`` is not an instance of a model with a collection.
            ValueError: The transaction writes the instance already.
        """
        return self._add(_Step("create", self._repository(instance, "create"), instance))

    def put(self, instance: _Persistence, /) -> Self:
        """Registers the write of the whole instance, as :meth:`Repository.put` makes it.

        Raises:
            TypeError: ``instance`` is not an instance of a model with a collection.
            ValueError: The transaction writes the instance already.
        """
        return self._add(_Step("put", self._repository(instance, "put"), instance))

    def save(self, instance: _Persistence, /, *, condition: Condition | bool | None = None) -> Self:
        """Registers the write of what changed in the instance, as :meth:`Repository.save` makes it.

        An instance that changed nothing (as the transaction commits) is not sent; one that was
        never read is created.

        Raises:
            TypeError: ``instance`` is not an instance of a model with a collection, or the
                condition is not one or is of another model.
            ValueError: The transaction writes the instance already, or there is a condition and
                the instance was not read from MongoDB (its save creates it).
        """
        repository = self._repository(instance, "save")
        _compiled(condition, repository.model_class)
        repository._check_save(instance, condition, "save")
        return self._add(_Step("save", repository, instance, condition))

    def update(
        self,
        target: Any,
        /,
        *actions: UpdateAction | RawPipeline,
        condition: Condition | bool | None = None,
        upsert: bool = False,
        model: type[_Persistence] | None = None,
        **shard_key: Any,
    ) -> Self:
        """Registers update actions of a document, as :meth:`Repository.update` makes them.

        ``target`` is an instance (its version is checked when it was read; once the transaction
        committed it holds the document as the transaction left it), or an id with ``model=`` and
        the values of the model's shard key fields as keywords.

        Raises:
            TypeError: An action or the condition is not one, or is of another model; or an id
                without ``model=``.
            ValueError: The transaction writes the instance already, there is no action and the
                model has no automatic field to set, or an action sets an automatic field.
        """
        repository = self._target(target, model, "update")
        plan = repository._plan_update(target, actions, condition, upsert, shard_key, "update")
        return self._add(_Step("update", repository, target, condition, plan))

    def delete(
        self,
        target: Any,
        /,
        *,
        condition: Condition | bool | None = None,
        model: type[_Persistence] | None = None,
        rules: bool = True,
        max_cascade: int | None = _rules.MAX_CASCADE,
        **shard_key: Any,
    ) -> Self:
        """Registers the delete of a document, as :meth:`Repository.delete` makes it.

        ``target`` is an instance (its version is checked when it was read), or an id with
        ``model=`` and the values of the model's shard key fields as keywords. A document that is
        gone already is no error, as with ``delete()``.

        The delete rules of the references to the document (``field(on_delete=...)``) apply in
        the transaction, once its writes are sent: what they cascade to is deleted, references
        are set to ``None`` or pulled, and a ``"deny"`` rule that a document still meets then
        aborts it (``TransactionCanceledError``, with a ``ReferencedError`` for this write), as
        do cascades that delete more than ``max_cascade`` documents (10,000 by default; ``None``
        for no bound). ``rules=False`` deletes without them.

        Raises:
            TypeError: The condition is not one, or is of another model; or an id without ``model=``;
                or ``max_cascade`` is not an int or ``None``.
            ValueError: The transaction writes the instance already, or ``max_cascade`` is negative.
        """
        _rules.check_max_cascade(max_cascade, "tx.delete")
        repository = self._target(target, model, "delete")
        plan = repository._plan_delete(target, condition, shard_key, "delete")
        return self._add(_Step("delete", repository, target, condition, plan, rules=rules, max_cascade=max_cascade))

    def _model_of(
        self, filter: Condition | bool, actions: Sequence[Any], model: type[_Persistence] | None, method: str
    ) -> Repository[Any]:
        """The repository of a write by filter: that of ``model``, or of the model its paths are of."""
        self._open(method)
        if model is not None:
            if not isinstance(model, type) or not issubclass(model, _Persistence):
                raise TypeError(f"model= takes a model class, got {model!r}")
            return self.client.model(model)
        owners = models_of(filter, actions)
        found = next((owner for owner in owners if all(issubclass(owner, other) for other in owners)), None)
        if found is None:
            names = ", ".join(sorted(owner.__name__ for owner in owners))
            raise TypeError(
                f"tx.{method}(): the paths of its filter and actions are of {names} models, which write several "
                f"collections: register one write for each, or name the model with model="
                if owners
                else f"tx.{method}() cannot tell the model of a filter that has no path of one: "
                f"tx.{method}(..., model=Post)"
            )
        return self.client.model(found)

    def update_many(
        self,
        filter: Condition | bool,
        /,
        *actions: UpdateAction | RawPipeline,
        upsert: bool = False,
        model: type[_Persistence] | None = None,
    ) -> Self:
        """Registers update actions of every document that meets ``filter``, as :meth:`Repository.update_many` does.

        The model is the one the paths of the filter and the actions are of (the narrowest, when
        a subclass and its bases are named), or ``model=`` for a filter that has no path (``bsonic.raw_filter()``).
        It runs no hooks, and no instance is updated: read what changed after the commit. With
        ``upsert``, a filter that matches nothing inserts one document, with the defaults of the
        other fields, as ``update_many(..., upsert=True)`` does.

        Example::

            tx.update_many(Post.author == ada.id, Post.author_name.set("Ada L"))

        Raises:
            TypeError: A filter or an action is not one or is of another model, the paths name
                models of several collections, or there is no model to tell.
            ValueError: There is no action and the model has no automatic field to set, an
                action sets an automatic field, or an upsert would leave a field without a value.
        """
        repository = self._model_of(filter, actions, model, "update_many")
        plan = repository._plan_update_many(filter, actions, upsert, "update_many", unwritten=[])
        return self._add(_Step("update_many", repository, None, plan=plan))

    def delete_many(
        self,
        filter: Condition | bool,
        /,
        *,
        model: type[_Persistence] | None = None,
        rules: bool = True,
        max_cascade: int | None = _rules.MAX_CASCADE,
    ) -> Self:
        """Registers the delete of every document that meets ``filter``, as :meth:`Repository.delete_many` makes it.

        The model is the one the paths of the filter are of, or ``model=`` for a filter that has
        no path (``bsonic.raw_filter({})``, every document of the model). It runs no hooks. When
        references to the model declare delete rules, the ids of the documents it deletes are
        read in the transaction first, and the rules apply as :meth:`delete`'s do (``rules=False``
        and ``max_cascade`` as there).

        Example::

            tx.delete(ada)
            tx.delete_many(Post.author == ada.id)

        Raises:
            TypeError: The filter is not one or is of another model, or there is no model to tell;
                or ``max_cascade`` is not an int or ``None``.
            ValueError: ``max_cascade`` is negative.
        """
        _rules.check_max_cascade(max_cascade, "tx.delete_many")
        repository = self._model_of(filter, (), model, "delete_many")
        plan = repository._plan_delete_many(filter)
        return self._add(_Step("delete_many", repository, None, filter, plan, rules=rules, max_cascade=max_cascade))

    def check(
        self,
        target: Any,
        condition: Condition | bool | None = None,
        /,
        *,
        model: type[_Persistence] | None = None,
        **shard_key: Any,
    ) -> Self:
        """Registers a check: the transaction commits only if the document exists and meets ``condition``.

        A transaction reads a snapshot, and MongoDB aborts it only when another writer changes a
        document that it writes too: a document it only read may change before the commit, and
        both commit. So a check is a write: an update of the document's version alone, whose
        filter is the id, the version the instance was read with and ``condition``. A writer that
        changes the document meanwhile then conflicts with the transaction (one of them is
        retried, and sees the other's write). The model needs a version (``bsonic.version()``);
        the instance gets the new version once the transaction committed, and its other fields
        stay as they were (``updated_at`` too).

        Example::

            tx.check(account, Account.status == "active")  # the instance as read, and active
            tx.check(account_id, Account.status == "active", model=Account)

        Raises:
            TypeError: The model has no version field, the condition is not one or is of
                another model, or an id without ``model=``.
            ValueError: The transaction writes the instance already.
        """
        repository = self._target(target, model, "check")
        plan = repository._plan_check(target, condition, shard_key, "check")
        return self._add(_Step("check", repository, target, condition, plan))

    # ---- the commit ----------------------------------------------------------------------------

    async def commit(self) -> None:
        """Runs the hooks of the writes, sends them in a transaction, and commits it.

        A transaction without writes sends nothing.

        Raises:
            TransactionCanceledError: A write failed (a condition, a version, a document gone, a
                unique index): the transaction was aborted, and nothing was applied.
            TransactionConflictError: MongoDB aborted the transaction on every attempt until the
                ``timeout`` (nothing was applied; ``.retryable``).
            WriteOutcomeUnknownError: The commit's outcome is unknown: the writes may have been
                applied. Each instance remembers its write, and its next write settles it.
            UnsupportedTopologyError: The client is connected to a standalone server.
            RuntimeError: The transaction was committed already.
            Exception: A hook or a model validator raised (nothing was sent), or an ``after_*``
                hook raised (the transaction committed, and every instance holds its write).
        """
        self._open("commit")
        self._state = "committing"
        try:
            if not self._steps:
                return
            models = {step.repository.model_class for step in self._steps}
            with self.client._model_span(models.pop() if len(models) == 1 else None, "transact"):
                await self._commit()
        finally:
            self._state = "done"

    async def _commit(self) -> None:
        planned: list[_Planned] | None = None
        written = _Written()
        sent = False  # every write of the attempt was sent, and the commit may have been

        async def attempt(session: Session) -> None:
            nonlocal planned, written, sent
            sent = False
            if planned is None:
                planned = await _prepare(self._steps)  # once: the writes are sent again as they are
            written = await _write(session, planned)
            sent = True

        try:
            await self.client.run_transaction(
                attempt,
                timeout=self._timeout,
                read_concern=self._read_concern,
                write_concern=self._write_concern,
                max_commit_time=self._max_commit_time,
            )
        except (WriteOutcomeUnknownError, asyncio.CancelledError) as error:
            # The commit was sent (and is not sent again): each instance's next write settles it,
            # after the core ended the commit that a cancelled call left it to finish.
            if sent and planned is not None:
                cancelled = isinstance(error, asyncio.CancelledError)
                for _, _, write in planned:
                    _remember(write, cancelled=cancelled)
            raise
        assert planned is not None
        await _settle(planned, written)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        if exc_type is None:
            await self.commit()


async def _prepare(steps: Sequence[_Step]) -> list[_Planned]:
    """Prepares the writes in order: hooks before the write, validators, encodings.

    Raises:
        Exception: What the first write that cannot be prepared raised, with a note of its place.
    """
    planned: list[_Planned] = []
    # Only a write that stores the instance writes its changes: a delete or an update (its actions) does not.
    queued = _WrittenIds(lambda: (step.target for step in steps if step.kind in _STORES))
    for position, step in enumerate(steps):
        try:
            write = await step.prepared(queued)
        except Exception as error:
            error.add_note(
                f"(write {position} of the transaction: {step.kind}() of {with_article(step.model.__name__)})"
            )
            raise
        if write is not None:
            planned.append((position, step, write))
    return planned


@dataclass(slots=True)
class _Written:
    """What the writes of a transaction did, which the instances take once it committed."""

    #: The documents of the updated instances, by their place among the prepared writes.
    documents: dict[int, bytes] = dataclasses.field(default_factory=dict)
    #: The deletes whose document was gone already (as ``delete()`` returns ``None`` for).
    gone: set[int] = dataclasses.field(default_factory=set)
    #: What applied the delete rules: the ``after_*`` hooks of the documents they reached (``hooks=True``).
    rules: _rules.Applying | None = None


async def _write(session: Session, planned: Sequence[_Planned]) -> _Written:
    """Sends the writes in the session's transaction: what they did, with the updated instances' documents.

    The writes to each database go in one request, in order. MongoDB stops at a write it
    refuses, and aborts the transaction; a write that matched nothing is no error to it, so bsonic
    reads why (in the transaction, which is still in progress) and stops.

    Raises:
        TransactionCanceledError: A write failed; the transaction is to be aborted.
        BsonicError: MongoDB aborted the transaction (``TransientTransactionError``: it runs
            again), or a request got no answer.
    """
    client = session.client
    outcomes: list[BulkWriteOutcome] = []
    errors: dict[int, tuple[str, BsonicError]] = {}
    gone: set[int] = set()
    ruled = _ruled(planned)
    applying = (
        _rules.Applying(
            client,
            session,
            "tx.delete",
            planned[min(ruled)][2].cls,
            # (A collection that a write creates is not listed outside the transaction before its commit.)
            written={".".join(write.repository._namespace()) for _, _, write in planned},
        )
        if ruled
        else None
    )
    #: The deletes whose documents own GridFS files (owns_files=): their files are read before them.
    owning = {index for index in ruled if applying is not None and applying.owned(planned[index][2].cls)}
    #: The ids that each write by filter with rules deletes, read in the transaction before it.
    deleting: dict[int, list[Any]] = {}
    #: The ids of the files of the document of each delete of one that owns files, read before it.
    documents: dict[int, bytes] = {}
    while len(outcomes) < len(planned) and not errors:
        start = len(outcomes)
        database = _database(planned[start][2])
        end = next(
            (
                index
                for index in range(start, len(planned))
                if _database(planned[index][2]) != database
                or (index > start and index in ruled and planned[index][1].kind == "delete_many")
                or (index > start and index in owning)
            ),
            len(planned),
        )
        if start in ruled and planned[start][1].kind == "delete_many":
            step = planned[start][1]
            assert step.condition is not None  # the filter of a write by filter
            assert applying is not None
            query = _rules.stored(step.repository._within(session), step.condition)
            deleting[start] = await applying.read_ids(query, confirmed=True)
        elif start in owning:
            write = planned[start][2]
            assert applying is not None
            assert write.filter is not None
            found = await write.repository._within(session).collection._find_one_raw(
                write.filter, projection=applying.projection(write.cls)
            )
            if found is not None:
                documents[start] = found
        writes = [write for _, _, write in planned[start:end]]
        answered, _, failure = await client._bulk_write(
            [write.request(*write.repository._namespace()) for write in writes],
            ordered=True,
            concerns=NONE,
            target=target_of(writes),
            session=session,
        )
        outcomes.extend(answered)
        for code, payload in answered:
            if code == _FAILED and isinstance(payload, BsonicError) and _TRANSIENT in payload.labels:
                raise payload  # MongoDB aborted the transaction: it runs again
            if code not in (_INSERTED, _UPDATED, _DELETED, _FAILED, _NOT_SENT):  # no answer
                if isinstance(failure, BaseException):
                    raise failure
                message = "a write of the transaction got no answer, so the transaction is aborted"
                raise InvalidResponseError(message)
        # A write MongoDB refused aborted the transaction: why the others matched nothing is read
        # outside it, as committed.
        aborted = any(code == _FAILED for code, _ in answered)
        for index in range(start, end):
            _, step, write = planned[index]
            code, payload = outcomes[index]
            if code == _FAILED:
                if isinstance(payload, DuplicateKeyError):
                    errors[index] = ("DuplicateKey", await _explained(write.duplicate(payload, step.kind), step))
                else:
                    errors[index] = (_code_name(payload), payload)
            elif _may_match_nothing(write) and _matched_nothing(outcomes[index]):
                reading = write if aborted else dataclasses.replace(write, repository=write.repository._within(session))
                reason = await _explained(reading.refusal(step.kind, refused=aborted), step)
                if write.kind == "delete" and isinstance(reason, DocumentNotFoundError):
                    gone.add(index)  # a delete of a document gone already is no error
                else:
                    errors[index] = ("ConditionalCheckFailed", reason)
            elif write.kind == "delete" and not write.multi and _matched_nothing(outcomes[index]):
                gone.add(index)
    if errors:
        outcomes.extend((_NOT_SENT, None) for _ in range(len(outcomes), len(planned)))
        raise _canceled(planned, outcomes, errors)
    if applying is not None:
        await _apply_rules(applying, planned, outcomes, ruled, deleting, documents, gone)
    return _Written(await _read_updated(session, planned), gone, applying)


def _ruled(planned: Sequence[_Planned]) -> set[int]:
    """The deletes among the writes whose model's documents are referred to by fields with delete rules."""
    found: set[int] = set()
    for index, (_, step, write) in enumerate(planned):
        if step.rules and step.kind in ("delete", "delete_many") and step.repository._delete_rules(write.cls):
            found.add(index)
    return found


async def _apply_rules(
    applying: _rules.Applying,
    planned: Sequence[_Planned],
    outcomes: Sequence[BulkWriteOutcome],
    ruled: set[int],
    deleting: dict[int, list[Any]],
    documents: dict[int, bytes],
    gone: set[int],
) -> None:
    """Applies the delete rules of the deletes once every write was sent, in the transaction (ADR 0038).

    A ``"deny"`` rule is checked last, so that a document the transaction changes or deletes
    does not count. A refused delete aborts the transaction as a failed write does. The files
    that the deleted documents own (ADR 0058) are deleted once the transaction commits.

    Raises:
        TransactionCanceledError: A ``"deny"`` rule refused a delete, or a cascade goes too deep or
            deletes more documents than its delete's ``max_cascade``.
    """
    try:
        for index in sorted(ruled):
            if index in gone:
                continue
            _, step, write = planned[index]
            applying.skip = step.repository._skip  # (the hooks of what its rules reach skip what it skips)
            if step.kind == "delete":
                if not _matched_nothing(outcomes[index]):
                    if index in documents:
                        applying.own(write.cls, [documents[index]])
                    await applying.plan(
                        write.cls, [write.id_value], method="tx.delete", tag=index, max_cascade=step.max_cascade
                    )
            elif deleting.get(index):
                await applying.plan(
                    write.cls, deleting[index], method="tx.delete_many", tag=index, max_cascade=step.max_cascade
                )
        await applying.write()
        await applying.check_denies()
        await applying.delete_files()  # as the transaction commits
    except ReferencedError as error:
        failed = applying.refused if isinstance(applying.refused, int) else min(ruled)
        raise _canceled(planned, outcomes, {failed: ("ConditionalCheckFailed", error)}) from error


def _code_name(error: Any) -> str:
    if isinstance(error, BsonicError):
        return error.code_name or (f"code {error.code}" if error.code is not None else type(error).__name__)
    return type(error).__name__


async def _explained(reason: Awaitable[BsonicError], step: _Step) -> BsonicError:
    """The error that says why a write failed, or one that says that reading why failed."""
    try:
        return await reason
    except BsonicError as problem:
        error = ConditionalCheckFailedError(
            f"{step.kind}(): the {step.model.__name__} write failed, and reading why failed too "
            f"({type(problem).__name__}); read the document to see"
        )
        error.__cause__ = problem
        return error


def _canceled(
    planned: Sequence[_Planned], outcomes: Sequence[BulkWriteOutcome], errors: dict[int, tuple[str, BsonicError]]
) -> TransactionCanceledError:
    """The error of a transaction that a failed write aborted: what each write did."""
    reasons: list[CancellationReason] = []
    for index, (position, step, _) in enumerate(planned):
        failed = errors.get(index)
        if failed is not None:
            code, error = failed
            reasons.append(CancellationReason(position, step.operation, code, error, step.target))
        else:
            code = "NotSent" if outcomes[index][0] == _NOT_SENT else "None"
            reasons.append(CancellationReason(position, step.operation, code, None, step.target))
    failures = [reason for reason in reasons if reason.error is not None]
    first = failures[0]
    assert first.error is not None
    more = f" ({len(failures) - 1} more failed: see .cancellation_reasons)" if len(failures) > 1 else ""
    message = (
        f"transaction: its {first.operation} (write {first.index}) failed, so the transaction was aborted and "
        f"nothing was applied{more}: {first.error.message or first.error}"
    )
    canceled = TransactionCanceledError(
        message, cancellation_reasons=reasons, errors=[reason.error for reason in failures if reason.error]
    )
    canceled.operation = "transaction"
    if first.code != "ConditionalCheckFailed":  # MongoDB refused it: its code
        canceled.code = first.error.code
        canceled.code_name = first.error.code_name or ("DuplicateKey" if first.code == "DuplicateKey" else None)
    canceled.__cause__ = first.error
    return canceled


async def _read_updated(session: Session, planned: Sequence[_Planned]) -> dict[int, bytes]:
    """The documents of the instances updated, as the transaction leaves them: a read per collection.

    Read in the transaction, after its writes, so that they are what the commit applies.
    """
    groups: dict[tuple[str, str], list[int]] = {}
    for index, (_, step, write) in enumerate(planned):
        if step.kind == "update" and write.instance is not None:
            collection = write.repository.collection
            groups.setdefault((collection.database.name, collection.name), []).append(index)
    documents: dict[int, bytes] = {}
    for indices in groups.values():
        writes = [planned[index][2] for index in indices]
        repository = writes[0].repository._within(session)
        if len(writes) == 1:
            write = writes[0]
            filter = repository._id_filter(write.id_value)
            if write.shard:
                filter.update(write.shard)
            data = await repository.collection._find_one_raw(filter)
            if data is not None:
                documents[indices[0]] = data
            continue
        ids = [repository._id_filter(write.id_value)["_id"]["$eq"] for write in writes]
        # The ids as a read returns them, by value (a scan only for those that do not hash: documents).
        by_id: dict[Any, list[int]] = {}
        unhashable: list[tuple[Any, int]] = []
        for index, key in zip(indices, _core.decode(_core.encode({"ids": ids}))["ids"], strict=True):
            try:
                by_id.setdefault(key, []).append(index)
            except TypeError:
                unhashable.append((key, index))
        async for batch in repository.collection.find_raw_batches({"_id": {"$in": ids}}):
            for data in batch.documents():
                stored = _core.decode(data).get("_id")
                try:
                    found = by_id.get(stored, ())
                except TypeError:
                    found = [index for key, index in unhashable if key == stored]
                for index in found:
                    documents[index] = data
    return documents


async def _settle(planned: Sequence[_Planned], written: _Written) -> None:
    """Settles the instances of a committed transaction, then runs their ``after_*`` hooks.

    Raises:
        Exception: The first ``after_*`` hook that raised, once every hook ran.
    """
    done: list[_Prepared] = []
    for index, (_, step, write) in enumerate(planned):
        instance = write.instance
        if instance is None:
            continue
        repository = write.repository
        data = written.documents.get(index)
        if write.kind in ("create", "put", "delete") or write.expected is not _UNCHECKED or data is not None:
            # It replaced, removed or created the document (or found it gone), matched the version
            # read, or was read back: an earlier write of the instance whose outcome was unknown
            # no longer matters.
            _forget(instance)
        if step.kind == "check":
            repository._checked(write)
            continue
        if index in written.gone:
            continue  # as delete() of a document gone: the instance is left as it was
        if write.kind == "delete":
            object.__setattr__(instance, "_bsonic_raw", None)
        elif write.kind == "update":
            if data is not None:
                try:
                    repository._refill(instance, data)
                except DocumentDecodeError as error:
                    raise _applied_unread(error, "update() in a transaction") from error
                if repository._loading():
                    _after_load(instance, repository)
        else:
            assert write.document is not None
            repository._written(instance, write.document, write.stamps)
        done.append(write)
    hook_errors: list[Exception] = []
    for write in done:  # every instance is final before the first hook runs
        try:
            await _run_hooks(
                write.instance,
                write.info.schema,
                _AFTER_HOOKS[write.kind],
                write,
                skip=write.repository._skip,
                repository=write.repository,
            )
        except Exception as problem:  # noqa: BLE001 - raised once every hook ran
            hook_errors.append(problem)
    if written.rules is not None:
        try:
            await written.rules.run_after()  # of the documents the delete rules reached (hooks=True)
        except Exception as problem:  # noqa: BLE001 - raised once every hook ran
            hook_errors.append(problem)
    if hook_errors:
        raise hook_errors[0]
