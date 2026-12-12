"""Batches: many writes of instances in one request (docs/design/api.md section 6.6).

::

    async with client.batch_writer() as batch:  # several kinds of write, several collections
        batch.create(order)
        batch.update(account, Account.balance.decrement(amount))
        batch.delete(cart)

    await users.batch_create(new_users)  # the writes of one model: batch_create, batch_put, batch_delete

Each write is the write of one document that the repository's method of the same name makes,
with the same hooks, checks, automatic fields and errors, and the writes go to MongoDB together:
on MongoDB 8.0 and later as one ``bulkWrite`` command across collections (split at the server's
limits), before 8.0 the inserts into each collection as one ``insert_many``, and
every other write as a request of its own (each gets its own answer), sent concurrently. Inserts
alone go as an ``insert_many`` per collection on every version. A batch that writes to several
databases sends the writes of each database as an operation of its own, so that middleware sees
the database (``Request.database``) of every write.

Batches are unordered by default: MongoDB may apply their writes in any order, and goes on after
a write fails. With ``ordered=True`` they are applied in order, and the first that fails stops
the batch, a write that matched nothing too (a stale version, a condition that does not hold),
which MongoDB itself would go on after: each write that may match nothing ends a request, and the
next request goes only if it did not fail. They are not atomic: a write that failed leaves the
others written. Each written instance is bound, gets its automatic fields and runs its
``after_*`` hooks, as with the repository's method; and when writes failed,
:class:`~bsonic.errors.BatchWriteError` lists each with its error (``.failed``), the writes that
were not sent (``.unsent``) and what was written (``.result``). bsonic sends nothing again by
itself, and a write whose request the server answered is never queued again: when middleware
raises after the answer came, the writes are settled from it, and the exception raised then.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, Literal, Self

from bsonic._delete_rules import refuse_batch
from bsonic._utils import with_article
from bsonic.concerns import NONE, Concerns
from bsonic.errors import (
    BatchWrite,
    BatchWriteError,
    BsonicError,
    ConditionalCheckFailedError,
    DocumentNotFoundError,
    DuplicateKeyError,
    FailedWrite,
    WriteConcernError,
    WriteOutcomeUnknownError,
)
from bsonic.models import _fill, _get, _Persistence, _unresolved
from bsonic.repository import (
    _UNCHECKED,
    Repository,
    _compiled,
    _forget,
    _merge_skips,
    _remember,
    _run_hooks,
    _Settling,
    _union_skips,
    _WrittenIds,
)
from bsonic.results import BatchWriteResult
from bsonic.telemetry import _DELETED, _FAILED, _INSERTED, _NOT_SENT, _UPDATED

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Container, Iterator, Sequence
    from types import TracebackType

    from bsonic._core import BulkWriteOutcome, BulkWriteSpec
    from bsonic.client import Client
    from bsonic.collection import Collection
    from bsonic.concerns import WriteConcern
    from bsonic.database import Database
    from bsonic.expressions import Condition, RawPipeline, UpdateAction
    from bsonic.repository import HookSkips, _Prepared

__all__ = ["BatchWriter"]

type WriteKind = Literal["create", "put", "save", "update", "delete"]

#: The writes that store an instance as it is: a reference to it counts as written (:func:`prepare`).
_STORES: Final = frozenset({"create", "put", "save"})

#: The hook that runs after each kind of write.
_AFTER: dict[str, str] = {
    "create": "after_save",
    "put": "after_save",
    "save": "after_save",
    "update": "after_update",
    "delete": "after_delete",
}


#: Writes of a batch that go in one request: all of them are to collections of one database.
type Part = Sequence[tuple[Queued, _Prepared]]

#: The answer to a part of a batch: an outcome for each write, the write concern error, and the
#: failure that left writes without an answer (``CoreClient.bulk_write``).
type Answer = tuple[list[BulkWriteOutcome], Any, Any]

#: Takes the answer to a part of a batch as it comes, before middleware sees it.
type Answered = Callable[[Answer], object]

#: Sends a part of a batch, and gives ``Answered`` its answer as it comes: middleware may raise
#: after the server answered, and the answer still says what the writes did.
type Send = Callable[[Part, Answered], Awaitable[Answer]]


@dataclass(slots=True)
class Queued:
    """A write of a batch as it was asked for: checked, but not yet prepared (hooks run later)."""

    kind: WriteKind
    repository: Repository[Any]
    target: Any
    condition: Condition | bool | None = None
    #: An update or a delete, planned when it was queued.
    plan: _Prepared | None = None

    @property
    def model(self) -> type:
        return type(self.target) if isinstance(self.target, _Persistence) else self.repository.model_class

    def described(self) -> BatchWrite:
        return BatchWrite(self.kind, self.target, self.model)

    def prepared(self, queued: Container[int] | None = None) -> Awaitable[_Prepared | None]:
        """The write, prepared as its repository prepares it (``None``: a save of an unchanged instance).

        It is the repository's coroutine itself, which saves a coroutine of its own for each write.
        ``queued`` holds the ids of the instances the batch writes: a reference to one of them is
        to an instance that is written.
        """
        repository = self.repository
        if self.kind == "create":
            return repository._prepare_create(self.target, "create", queued)
        if self.kind == "put":
            return repository._prepare_put(self.target, "put", queued)
        if self.kind == "save":
            return repository._prepare_save(self.target, self.condition, "save", queued)
        assert self.plan is not None
        if self.kind == "update":
            return repository._prepare_update(self.plan, queued)
        return repository._prepare_delete(self.plan)


#: What a write that an earlier attempt had applied counts as in a ``BatchWriteResult``.
_FOUND: dict[str, str] = {"create": "created", "update": "updated", "delete": "deleted"}


@dataclass(slots=True)
class Settled:
    """What settling the earlier writes of a batch's instances found (:func:`settle`)."""

    #: The writes to prepare and send, with their places in the batch.
    sending: list[tuple[int, Queued]]
    #: The writes whose instance's earlier write is still unknown, in order, each with the number of
    #: writes to send before it and its error.
    unknown: list[tuple[int, Queued, WriteOutcomeUnknownError]] = field(default_factory=list)
    #: The writes of an ordered batch after the first of those: not sent.
    unsent: list[Queued] = field(default_factory=list)
    #: The writes that an earlier attempt had applied, counted as their kind counts in a result.
    found: dict[str, int] = field(default_factory=dict)
    #: The places of those writes in the batch: they are done, and never queued again.
    done: set[int] = field(default_factory=set)
    #: What settling a write raised (a cancellation too, in an ``after_*`` hook), with the place of the
    #: write not to queue again (``None`` when it stays queued, or is done): nothing is sent.
    raised: tuple[int | None, BaseException] | None = None

    def result(self) -> BatchWriteResult:
        """What the writes found applied count as."""
        return BatchWriteResult(**self.found, found_applied=sum(self.found.values()))

    def pending(self, queued: Sequence[Queued], *, but: int | None = None) -> list[Queued]:
        """The writes of the batch that are not done, but the one at ``but``: to be queued again."""
        return [entry for position, entry in enumerate(queued) if position not in self.done and position != but]


async def settle(queued: Sequence[Queued], *, ordered: bool) -> Settled | None:
    """Settles the earlier writes of the batch's instances whose outcome is unknown, before the batch is prepared.

    ``None`` when none of them has one to settle, as is common: the batch goes as it is.

    An instance's write that was sent without an answer, or cancelled, is settled as the instance's
    next write of its own settles it (``Repository._settle``): with one read of its document, the
    reads of the batch's instances made together, and settled in the batch's order. A write applied
    leaves the instance as it left the document (its ``after_*`` hooks run); the batch's write of the
    same kind (``create()``, ``delete()``, ``update()`` with the same actions) is then done, and is not
    sent again. A write that a read cannot settle (an update of a model without a version, say) keeps
    the batch's write from being sent: it fails with ``WriteOutcomeUnknownError``, whose ``.document``
    is the document read, and an ordered batch sends nothing after it. What settling a write raised
    is in ``.raised``, noted with its place in the batch, and stops the settling there; the writes
    found done before it stay done. A ``ValueError`` (an update that was applied changed fields that
    the instance has unsaved changes of) leaves the instance unsettled, and its write is not queued
    again. An ``after_*`` hook's exception, or a cancellation while one runs, comes once the instance
    is settled: its write is done, or stays queued to be sent.

    Raises:
        Exception: A read failed: nothing is sent.
    """
    get = object.__getattribute__  # the check of every write of every batch: kept cheap
    for entry in queued:
        try:
            if get(entry.target, "_bsonic_unresolved") is not None:
                break
        except AttributeError:  # an instance pydantic built, or read from a document, or the id of a delete
            _fill(entry.target, "_bsonic_unresolved")  # read at no cost from now on (an id is left as it is)
    else:
        return None
    settling: list[tuple[int, Queued, _Settling]] = []
    for position, entry in enumerate(queued):
        instance = entry.target
        if not isinstance(instance, _Persistence):  # a delete by id
            continue
        if _unresolved(instance) is None:
            continue
        needed = entry.repository._settling(instance, entry.kind)
        if needed is not None:
            settling.append((position, entry, needed))
    if not settling:
        return None
    reads = await asyncio.gather(
        *(entry.repository._settling_read(needed) for _, entry, needed in settling), return_exceptions=True
    )
    for read in reads:
        if isinstance(read, BaseException):
            raise read
    settled = Settled([])
    unknown: dict[int, WriteOutcomeUnknownError] = {}
    for (position, entry, needed), data in zip(settling, reads, strict=True):
        planned = entry.plan if entry.kind == "update" else None
        try:
            outcome = entry.repository._settled(entry.target, entry.kind, planned, needed, data)  # pyrefly: ignore[bad-argument-type]
        except WriteOutcomeUnknownError as error:
            unknown[position] = error
            continue
        except Exception as error:  # noqa: BLE001 - a ValueError, the instance unsettled: the caller raises it
            note(error, position, entry)
            settled.raised = (position, error)
            return settled
        if outcome == "done":
            settled.done.add(position)
            counted = _FOUND[entry.kind]
            settled.found[counted] = settled.found.get(counted, 0) + 1
        if outcome is not None:
            try:
                await entry.repository._settled_hooks(entry.target, needed)
            except BaseException as error:  # noqa: BLE001 - the caller raises it, once it kept what was found
                # The instance is settled: its write is done, or still to send (it stays queued).
                note(error, position, entry)
                settled.raised = (None, error)
                return settled
    stopped = False  # an ordered batch stops at a write that is still unknown
    for position, entry in enumerate(queued):
        if position in settled.done:
            continue
        if position in unknown:
            settled.unknown.append((len(settled.sending), entry, unknown[position]))
            stopped = stopped or ordered
        elif stopped:
            settled.unsent.append(entry)
        else:
            settled.sending.append((position, entry))
    return settled


async def prepare(queued: Sequence[Queued], positions: Sequence[int] | None = None) -> list[tuple[Queued, _Prepared]]:
    """Prepares the writes of a batch in order: hooks before the write, validators, encodings.

    ``positions`` are their places in the batch, when some of its writes are not sent (:func:`settle`).

    Raises:
        Exception: What the first write that cannot be prepared raised, with a note of its place
            in the batch (nothing is sent).
    """
    prepared: list[tuple[Queued, _Prepared]] = []
    # Only a write that stores the instance writes its changes: a delete or an update (its actions) does not.
    written = _WrittenIds(lambda: (entry.target for entry in queued if entry.kind in _STORES))
    for position, entry in zip(positions if positions is not None else range(len(queued)), queued, strict=True):
        try:
            # A create without before_save hooks is prepared without a coroutine of its own.
            write = entry.repository._prepare_create_now(entry.target, written) if entry.kind == "create" else None
            if write is None:
                write = await entry.prepared(written)
        except Exception as error:
            note(error, position, entry)
            raise
        if write is not None:
            prepared.append((entry, write))
    return prepared


def note(error: BaseException, position: int, entry: Queued) -> None:
    """Notes on ``error`` which write of a batch raised it."""
    error.add_note(f"(write {position} of the batch: {entry.kind}() of {with_article(entry.model.__name__)})")


def note_done(error: BaseException, queued: Sequence[Queued], found: Settled) -> None:
    """Notes on ``error``, raised before the batch sent anything, the writes that settling found done.

    An earlier attempt had applied them: their instances say so (bound, hooks run), and sent again
    they would fail (a ``create()`` as a duplicate). A batch writer drops them from its queue and
    counts them in its result instead.
    """
    if not found.done:
        return
    writes = [
        f"{position} ({queued[position].kind}() of {with_article(queued[position].model.__name__)})"
        for position in sorted(found.done)
    ]
    which = f"write {writes[0]}" if len(writes) == 1 else f"writes {', '.join(writes[:-1])} and {writes[-1]}"
    error.add_note(
        f"(an earlier attempt had applied {which} of the batch, as settling found: done, and not to be sent again)"
    )


def requests(part: Part) -> list[BulkWriteSpec]:
    """The writes of ``part`` as ``CoreClient.bulk_write`` takes them."""
    specs: list[BulkWriteSpec] = []
    repository: Repository[Any] | None = None
    namespace = ("", "")
    for _, write in part:
        if write.repository is not repository:  # the writes of a batch are mostly of one repository
            repository = write.repository
            namespace = repository._namespace()
        if write.kind == "create":  # (inlined: most writes of batches are creates)
            specs.append(("insert", *namespace, write.document))  # pyrefly: ignore[bad-argument-type]
        else:
            specs.append(write.request(*namespace))
    return specs


async def write_batch(
    prepared: Sequence[tuple[Queued, _Prepared]],
    send: Send,
    *,
    ordered: bool = False,
    settled: Callable[[BatchWriteResult], object] | None = None,
    found: Settled | None = None,
) -> BatchWriteResult:
    """Sends prepared writes with ``send``, settles each with its outcome, and runs ``after_*`` hooks.

    ``send`` sends a part of the batch, whose writes are all in one database, and applies the
    batch's order; ``ordered`` says whether it does, so that the batch stops at a write that
    matched nothing too (:func:`_send`). ``settled`` gets what was written once the writes are
    settled, before anything is raised. ``found`` is what settling the instances' earlier writes
    found (:func:`settle`): writes done already, counted, and writes not sent, which fail.

    Middleware that raises after the server answered a part does not make its writes look unsent:
    they are settled from the answer, and the middleware's exception is raised once the batch is
    settled (an ordered batch sends nothing after that part).

    Raises:
        BatchWriteError: Writes failed, were not sent, or were not acknowledged as the write
            concern asks; the others were written.
        BsonicError: The batch was not sent (nothing was written).
        Exception: An ``after_*`` hook raised, or middleware raised after the server answered;
            the writes are settled.
    """
    if not prepared and (found is None or not (found.unknown or found.found)):
        return BatchWriteResult()
    late: list[Exception] = []
    begun: set[int] = set()  # the writes of the parts handed to ``send``
    try:
        if prepared:
            outcomes, concern, error, explained = await _send(prepared, send, ordered, late, begun)
        else:  # every write was settled
            outcomes, concern, error, explained = [], None, None, {}
    except asyncio.CancelledError:
        # The core finishes what it sent (an ``operation.cancelled`` event says what), and never
        # sends the rest: the instances remember the writes that may have been sent, as they do
        # for a single write, so that their next write settles them.
        for index in begun:
            write = prepared[index][1]
            if not write.repository._in_transaction():  # a transaction cancelled is aborted
                _remember(write, cancelled=True)
        raise
    counts = {"created": 0, "replaced": 0, "updated": 0, "deleted": 0}
    if found is not None:
        for kind, count in found.found.items():
            counts[kind] += count
    done: list[_Prepared] = []
    failed: dict[int, BsonicError] = {}
    unsent: list[BatchWrite] = []
    explain: list[int] = []  # writes whose error a read says (or the index's declaration)
    for index, ((entry, write), (code, payload)) in enumerate(zip(prepared, outcomes, strict=True)):
        if code == _INSERTED:
            counts["created"] += 1
            done.append(write)
        elif code == _UPDATED:
            matched, _, upserted = payload
            if upserted is not None:
                counts["created"] += 1
                done.append(write)
            elif write.kind == "put":
                counts["replaced"] += 1
                done.append(write)
            elif matched:
                counts["updated"] += 1
                done.append(write)
            else:
                explain.append(index)
        elif code == _DELETED:
            if payload:
                counts["deleted"] += 1
                done.append(write)
            elif write.conditional:
                explain.append(index)
            # Otherwise the document was gone already, as delete() returns None for.
        elif code == _FAILED:
            if isinstance(payload, DuplicateKeyError):
                explain.append(index)
            else:
                failed[index] = payload
        elif code == _NOT_SENT:
            unsent.append(entry.described())
        else:
            failed[index] = _unknown(entry, error)
            _remember(write)  # the instance's next write settles it
    reads = [index for index in explain if index not in explained]
    answers = await asyncio.gather(*(_explained(_reason(*prepared[index], outcomes[index])) for index in reads))
    explained.update(zip(reads, answers, strict=True))
    for index in explain:
        entry, write = prepared[index]
        reason, problem = explained[index]
        if problem is not None:
            failed[index] = _unexplained(entry, problem)
        elif _gone(write, reason):
            continue
        elif reason is not None:
            failed[index] = reason
    for write in done:
        instance = write.instance
        if instance is None:
            continue
        if write.kind in ("create", "put", "delete") or write.expected is not _UNCHECKED:
            # It replaced, removed or created the document, or matched the version read: an earlier
            # write of the instance whose outcome was unknown no longer matters, or was not applied.
            _forget(instance)
        if write.kind == "update":  # an update leaves the instance as it was
            continue
        if write.kind == "delete":
            object.__setattr__(instance, "_bsonic_raw", None)
        else:
            assert write.document is not None
            write.repository._written(instance, write.document, write.stamps, write.info.schema)
    hook_errors: list[Exception] = []
    for write in done:  # every instance is final before the first hook runs
        point = _AFTER[write.kind]
        if write.instance is not None and (
            point in write.info.schema.hooks
            or (
                point in write.repository._hooks.points
                and write.repository._hooks.matching(point, type(write.instance))
            )
        ):
            try:
                await _run_hooks(
                    write.instance,
                    write.info.schema,
                    point,
                    write,
                    skip=write.repository._skip,
                    repository=write.repository,
                )
            except Exception as problem:  # noqa: BLE001 - raised once every hook ran
                hook_errors.append(problem)
    found_applied = sum(found.found.values()) if found is not None else 0
    result = BatchWriteResult(**counts, found_applied=found_applied)
    if settled is not None:
        settled(result)
    # Raised once the batch is settled: a hook's exception, or middleware's after an answer.
    surfaced = hook_errors[0] if hook_errors else late[0] if late else None
    unknown = found.unknown if found is not None else []
    if found is not None:
        unsent.extend(entry.described() for entry in found.unsent)  # after every write sent, in order
    if failed or unsent or unknown or concern is not None:
        failures: list[FailedWrite] = []
        settling = iter(unknown)  # in the batch's order: each before the writes sent after it
        waiting = next(settling, None)
        for index, (entry, _) in enumerate(prepared):
            while waiting is not None and waiting[0] <= index:
                failures.append(FailedWrite(waiting[1].kind, waiting[1].target, waiting[1].model, waiting[2]))
                waiting = next(settling, None)
            if index in failed:
                failures.append(FailedWrite(entry.kind, entry.target, entry.model, failed[index]))
        while waiting is not None:
            failures.append(FailedWrite(waiting[1].kind, waiting[1].target, waiting[1].model, waiting[2]))
            waiting = next(settling, None)
        total = len(prepared) + found_applied + len(unknown) + (len(found.unsent) if found is not None else 0)
        raised = BatchWriteError(
            _message(total, failures, unsent, concern),
            failed=failures,
            unsent=unsent,
            result=result,
            write_concern_error=concern if isinstance(concern, WriteConcernError) else None,
        )
        raised.operation = "bulk_write"
        if surfaced is not None:
            raise raised from surfaced
        if isinstance(error, Exception):
            raise raised from error  # why writes were not sent, or got no answer
        raise raised
    if surfaced is not None:
        raise surfaced
    return result


type Explained = tuple[BsonicError | None, Exception | None]


def _may_match_nothing(write: _Prepared) -> bool:
    """Whether MongoDB may answer the write by matching nothing, which is no error to it."""
    if write.multi:
        return False  # a write by filter that matches nothing is no failure
    if write.kind in ("save", "update"):
        return not write.upsert
    return write.kind == "delete" and write.conditional


def _database(write: _Prepared) -> str:
    return write.repository.collection.database.name


def _ends_part(prepared: Part, index: int) -> bool:
    """Whether a part of an ordered batch ends at the write at ``index``.

    It does at a write that may match nothing, and at the last write before one to another
    database.
    """
    write = prepared[index][1]
    following = index + 1
    return _may_match_nothing(write) or (
        following < len(prepared) and _database(prepared[following][1]) != _database(write)
    )


async def _answer(send: Send, part: Part, late: list[Exception]) -> Answer:
    """Sends ``part``: its answer, even when middleware raised after the server gave it.

    That exception goes in ``late``, to be raised once the batch is settled: the writes were
    sent, and must not look unsent (whoever sends them again might apply them twice).

    Raises:
        Exception: Nothing was sent: what the core raised (it raises only then), or what middleware
            raised before the request went.
    """
    answers: list[Answer] = []
    try:
        return await send(part, answers.append)
    except Exception as problem:
        if not answers:
            raise
        late.append(problem)
        return answers[-1]


async def _send(
    prepared: Part, send: Send, ordered: bool, late: list[Exception], begun: set[int]
) -> tuple[list[BulkWriteOutcome], Any, Any, dict[int, Explained]]:
    """Sends the batch: an outcome for each write, and what else the answers said.

    It returns the outcomes, the write concern error, the failure that left writes without an
    answer, and the errors of the writes that matched nothing that it read already. What
    middleware raised after a part was answered goes in ``late`` (:func:`_answer`), and the
    positions of the writes of each part as it is handed to ``send`` in ``begun``.

    The writes to each database go in parts of their own (an operation each, which middleware
    sees the database of). MongoDB stops an ordered bulk write only at a write it refuses: a write
    that matched nothing (a stale version, a condition that does not hold) is an answer like any
    other, and the writes after it are applied. So an ordered batch goes in parts that each end at
    a write that may match nothing (or before a write to another database), and the next part goes
    only if that write did not fail. It stops after a part whose middleware raised too.

    Raises:
        Exception: Nothing was sent: what the first part raised.
    """
    if not ordered:
        return await _send_unordered(prepared, send, late, begun)
    outcomes: list[BulkWriteOutcome] = []
    concern: Any = None
    error: Any = None
    explained: dict[int, Explained] = {}
    while len(outcomes) < len(prepared):
        start = len(outcomes)
        end = next((index + 1 for index in range(start, len(prepared)) if _ends_part(prepared, index)), len(prepared))
        begun.update(range(start, end))
        try:
            answered, part_concern, part_error = await _answer(send, prepared[start:end], late)
        except Exception as problem:
            if not outcomes:
                raise
            error = problem  # this part was not sent, as the core raises only then
            break
        outcomes.extend(answered)
        concern = part_concern if concern is None else concern
        error = part_error if error is None else error
        if late:
            break  # middleware raised after this part was answered
        if any(code not in (_INSERTED, _UPDATED, _DELETED) for code, _ in answered):
            break  # MongoDB stopped at a write it refused, or the answer was lost
        last = end - 1
        if _may_match_nothing(prepared[last][1]) and _matched_nothing(answered[-1]):
            explained[last] = answer = await _explained(_reason(*prepared[last], answered[-1]))
            if not (answer[1] is None and _gone(prepared[last][1], answer[0])):
                break
    outcomes.extend((_NOT_SENT, None) for _ in range(len(outcomes), len(prepared)))
    return outcomes, concern, error, explained


async def _send_unordered(
    prepared: Part, send: Send, late: list[Exception], begun: set[int]
) -> tuple[list[BulkWriteOutcome], Any, Any, dict[int, Explained]]:
    """Sends an unordered batch: in one part, or a part for each database it writes to (each goes on its own)."""
    repository = prepared[0][1].repository
    parts: dict[str, list[int]] = {}
    if not all(write.repository is repository for _, write in prepared):  # several collections
        for index, (_, write) in enumerate(prepared):
            parts.setdefault(_database(write), []).append(index)
    if len(parts) <= 1:
        begun.update(range(len(prepared)))
        outcomes, concern, error = await _answer(send, prepared, late)
        return outcomes, concern, error, {}
    outcomes = [(_NOT_SENT, None)] * len(prepared)
    concern: Any = None
    error: Any = None
    refused: Exception | None = None  # why the first part that was not sent was not
    sent = False
    for positions in parts.values():
        begun.update(positions)
        try:
            answered, part_concern, part_error = await _answer(send, [prepared[index] for index in positions], late)
        except Exception as problem:  # noqa: BLE001 - its writes were not sent; raised if no part was
            refused = problem if refused is None else refused
            continue
        sent = True
        for index, outcome in zip(positions, answered, strict=True):
            outcomes[index] = outcome
        concern = part_concern if concern is None else concern
        error = part_error if error is None else error
    if not sent:
        assert refused is not None
        raise refused
    return outcomes, concern, error if error is not None else refused, {}


def _matched_nothing(outcome: BulkWriteOutcome) -> bool:
    code, payload = outcome
    if code == _UPDATED:
        matched, _, upserted = payload
        return not matched and upserted is None
    return code == _DELETED and not payload


def _reason(entry: Queued, write: _Prepared, outcome: BulkWriteOutcome) -> Awaitable[BsonicError]:
    """The error of a write that matched nothing, or that a unique index refused."""
    code, payload = outcome
    if code == _FAILED:
        return write.duplicate(payload, entry.kind)
    return write.refusal(entry.kind)


def _gone(write: _Prepared, reason: BsonicError | None) -> bool:
    """Whether the write is a delete of a document that was gone already, which is no error."""
    return write.kind == "delete" and isinstance(reason, DocumentNotFoundError)


async def _explained(reason: Awaitable[BsonicError]) -> Explained:
    """The error that says why a write was refused, or what failed as bsonic read why."""
    try:
        return await reason, None
    except Exception as problem:  # noqa: BLE001 - the write's error says the read failed
        return None, problem


def _target(part: Part) -> Database | Collection:
    """What a request of a batch writer acts on, as middleware and spans see it (see :func:`target_of`)."""
    return target_of([write for _, write in part])


def target_of(writes: Sequence[_Prepared]) -> Database | Collection:
    """What a request of writes acts on, as middleware and spans see it.

    The collection it writes to (named with its model, when the writes are of one model's
    repository), or the database of the collections it writes to.
    """
    collection = writes[0].repository.collection
    collections = [write.repository.collection for write in writes]
    if any(other != collection for other in collections):
        return collection.database
    if any(other._model is not collection._model for other in collections):
        return collection.database[collection.name]  # models that share the collection: it names none
    return collection


def _unknown(entry: Queued, cause: BsonicError | None) -> WriteOutcomeUnknownError:
    """The error of a write whose request was sent and lost its answer."""
    reason = type(cause).__name__ if cause is not None else "no answer"
    error = WriteOutcomeUnknownError(
        f"{entry.kind}() of {with_article(entry.model.__name__)}: its request got no answer ({reason}), so it may "
        "have been applied; bsonic does not send it again: read the document to see whether it was applied"
    )
    error.message = str(error)
    error.operation = "bulk_write"
    error.__cause__ = cause
    return error


def _unexplained(entry: Queued, cause: Exception) -> ConditionalCheckFailedError:
    """The error of a write that was refused, when the read that would say why failed."""
    error = ConditionalCheckFailedError(
        f"{entry.kind}() of {with_article(entry.model.__name__)} was refused, and reading the document to say why "
        f"failed ({type(cause).__name__})"
    )
    error.__cause__ = cause
    return error


def _message(total: int, failed: Sequence[FailedWrite], unsent: Sequence[BatchWrite], concern: Any) -> str:
    parts: list[str] = []
    if failed:
        first = failed[0]
        parts.append(
            f"{len(failed)} of the batch's {total} writes failed, the first ({first.kind}() of "
            f"{with_article(first.model.__name__)}) with {type(first.error).__name__}: {first.error}"
        )
    if unsent:
        parts.append(f"{len(unsent)} {'was' if len(unsent) == 1 else 'were'} not sent")
    if concern is not None:
        parts.append(f"the writes were not acknowledged as the write concern asks ({concern})")
    return "; ".join(parts) + " (see .failed, .unsent and .write_concern_error; .result counts what was written)"


class BatchWriter:
    """Collects writes of instances, of any models, and sends them together.

    Get one from :meth:`Client.batch_writer() <bsonic.Client.batch_writer>`. The writes are
    sent when the ``async with`` block ends, or by :meth:`flush`. A block that raises sends
    nothing: what was queued stays in the writer (``len(batch)``), and ``await batch.flush()``
    sends it.

    Each method queues the write that the repository's method of the same name makes, checked
    as it is queued (the update actions and conditions); hooks, model validators and encodings
    run as the batch is sent, in the order of the batch. A batch writes each instance once: an
    instance queued again raises ``ValueError``. Instances are written through the repository
    that last read or wrote them, or ``client.model()`` of their class.

    Example::

        async with client.batch_writer() as batch:
            batch.create(order)
            batch.update(account, Account.balance.decrement(amount))
            batch.delete(cart)

    Attributes:
        client: The client.
        ordered: Whether the writes are applied in order, stopping at the first that fails.
        result: What the writer has written, over every flush.
    """

    def __init__(self, client: Client, *, ordered: bool = False, write_concern: WriteConcern | None = None) -> None:
        if not isinstance(ordered, bool):
            raise TypeError(f"ordered must be a bool, got {type(ordered).__name__}")
        self.client = client
        self.ordered = ordered
        self._concerns: Concerns = NONE.replaced(write_concern=write_concern)
        self._pending: list[Queued] = []
        self._instances: set[int] = set()
        self.result = BatchWriteResult()
        # The hooks that the writes queued now skip (see `without_hooks`), and the repositories made for them.
        self._skip: HookSkips = None
        self._hookless: dict[Repository[Any], Repository[Any]] = {}

    def __len__(self) -> int:
        return len(self._pending)

    def __repr__(self) -> str:
        return f"<bsonic.BatchWriter of {len(self._pending)} writes>"

    def _repository(self, instance: object, method: str) -> Repository[Any]:
        """The repository that writes ``instance``: the one that last read or wrote it, if of this client.

        Raises:
            TypeError: ``instance`` is not an instance of a model with a collection.
            ValueError: The batch writes ``instance`` already.
        """
        if not isinstance(instance, _Persistence):
            raise TypeError(f"batch.{method}() takes an instance of a model, got {type(instance).__name__}")
        if id(instance) in self._instances:
            raise ValueError(
                f"batch.{method}(): the batch writes this {type(instance).__name__} instance already, and writes each "
                "instance once (MongoDB may apply the writes of a batch in any order)"
            )
        bound = _get(instance, "_bsonic_repo")
        if isinstance(bound, Repository) and bound.client is self.client:
            repository = bound._outside()  # a batch's writes each have their outcome: never in a transaction
        else:
            repository = self.client.model(type(instance))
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
        """The writes queued in the block skip their instances' hooks: all of them, or those named.

        As :meth:`Repository.without_hooks <bsonic.Repository.without_hooks>` does for the
        repository's writes: the ``before_*`` and ``after_*`` hooks do not run, and validators,
        automatic fields, checks and errors still apply. The block is for the writes of many models,
        so a name that a model has no hook of skips nothing for it. Blocks nest and add up; writes
        queued outside the block run their hooks.

        Example::

            async with client.batch_writer() as batch:
                batch.create(order)  # its hooks run
                with batch.without_hooks():
                    batch.create(imported)  # none do
                    with batch.without_hooks("send_welcome"):  # the same: all are skipped already
                        batch.put(other)
        """
        if not all(isinstance(name, str) for name in names):
            raise TypeError("without_hooks() takes the names of hook methods (strings), or none for every hook")
        previous, hookless = self._skip, self._hookless
        self._skip, self._hookless = _merge_skips(previous, names), {}
        try:
            yield
        finally:
            self._skip, self._hookless = previous, hookless

    def _queue(self, entry: Queued) -> None:
        self._pending.append(entry)
        self._instances.add(id(entry.target))

    def create(self, instance: _Persistence, /) -> None:
        """Queues the creation of the instance's document, as :meth:`Repository.create` makes it.

        Raises:
            TypeError: ``instance`` is not an instance of a model with a collection.
            ValueError: The batch writes the instance already.
        """
        self._queue(Queued("create", self._repository(instance, "create"), instance))

    def put(self, instance: _Persistence, /) -> None:
        """Queues the write of the whole instance, as :meth:`Repository.put` makes it.

        Raises:
            TypeError: ``instance`` is not an instance of a model with a collection.
            ValueError: The batch writes the instance already.
        """
        self._queue(Queued("put", self._repository(instance, "put"), instance))

    def save(self, instance: _Persistence, /, *, condition: Condition | bool | None = None) -> None:
        """Queues the write of what changed in the instance, as :meth:`Repository.save` makes it.

        An instance that changed nothing is not sent; one that was never read is created.

        Raises:
            TypeError: ``instance`` is not an instance of a model with a collection, or the
                condition is not one or is of another model.
            ValueError: The batch writes the instance already, or there is a condition and the
                instance was not read from MongoDB (its save creates it).
        """
        repository = self._repository(instance, "save")
        _compiled(condition, repository.model_class)
        repository._check_save(instance, condition, "save")
        self._queue(Queued("save", repository, instance, condition))

    def update(
        self,
        instance: _Persistence,
        /,
        *actions: UpdateAction | RawPipeline,
        condition: Condition | bool | None = None,
        upsert: bool = False,
    ) -> None:
        """Queues update actions of the instance's document, as :meth:`Repository.update` makes them.

        The instance is left as it was, as with ``update(returning=False)``: ``refresh()`` it
        before saving it.

        Raises:
            TypeError: An action or the condition is not one, or is of another model.
            ValueError: There is no action, or an action sets an automatic field.
        """
        repository = self._repository(instance, "update")
        plan = repository._plan_update(instance, actions, condition, upsert, {}, "update")
        self._queue(Queued("update", repository, instance, condition, plan))

    def delete(
        self, instance: _Persistence, /, *, condition: Condition | bool | None = None, rules: bool = True
    ) -> None:
        """Queues the delete of the instance's document, as :meth:`Repository.delete` makes it.

        A document that is gone already counts as no delete, and is no error. A batch is not
        atomic, so it cannot apply delete rules: an instance of a model that references declare
        them for (``field(on_delete=...)``) is refused, unless ``rules=False`` says to delete it
        without them (``tx.delete()`` of a transaction applies them).

        Raises:
            ValueError: References to the model declare delete rules, and ``rules=False`` is not said.
        """
        repository = self._repository(instance, "delete")
        plan = repository._plan_delete(instance, condition, {}, "delete")
        if rules and (applied := repository._delete_rules(plan.cls)):
            refuse_batch(plan.cls, applied, "batch.delete")
        self._queue(Queued("delete", repository, instance, condition, plan))

    async def flush(self) -> BatchWriteResult:
        """Sends the writes queued, and returns what they did.

        Raises:
            BatchWriteError: Writes failed (each is in ``.failed`` with its error), or were not
                sent (``.unsent``); the others were written, and are no longer queued.
            Exception: A write could not be prepared (a hook or a model validator raised, a
                value cannot be stored), or the batch could not be sent: nothing was sent, and
                the writes stay queued, but for the one that could not be prepared. Or an
                ``after_*`` hook, or middleware after the server answered, raised: the writes
                were made, are settled and counted in :attr:`result`, and are no longer queued.
        """
        pending, self._pending = self._pending, []
        self._instances = set()
        if not pending:
            return BatchWriteResult()
        # One span is the parent of the batch's commands: named by its model, if it has only one.
        models = {entry.repository.model_class for entry in pending}
        with self.client._model_span(models.pop() if len(models) == 1 else None, "batch_write"):
            return await self._flush(pending)

    async def _flush(self, pending: list[Queued]) -> BatchWriteResult:
        try:
            found = await settle(pending, ordered=self.ordered)
        except BaseException:  # a read failed, or was cancelled: nothing was sent
            self._requeue(pending)
            raise
        if found is not None and found.raised is not None:
            # Nothing was sent: the writes stay queued, but those done and one whose instance is unsettled.
            position, error = found.raised
            self._unsent(pending, found, but=position)
            raise error
        prepared: list[tuple[Queued, _Prepared]] = []
        written = _WrittenIds(lambda: (entry.target for entry in pending if entry.kind in _STORES))
        for position, entry in enumerate(pending) if found is None else found.sending:
            try:
                write = await entry.prepared(written)
            except Exception as error:
                # Nothing was sent: the writes stay queued, but the one that raised and those done.
                note(error, position, entry)
                self._unsent(pending, found, but=position)
                raise
            except BaseException:  # cancelled: nothing was sent
                self._unsent(pending, found)
                raise
            if write is not None:
                prepared.append((entry, write))

        answered = False  # whether the server answered a part: its writes are never queued again

        async def send(part: Part, answer: Answered) -> Answer:
            def heard(output: Answer) -> None:
                nonlocal answered
                answered = True
                answer(output)

            return await self.client._bulk_write(
                requests(part), ordered=self.ordered, concerns=self._concerns, target=_target(part), answered=heard
            )

        try:
            return await write_batch(prepared, send, ordered=self.ordered, settled=self._count, found=found)
        except BatchWriteError:
            raise  # the writes are settled, and are no longer queued
        except Exception:
            if not answered:  # the core raises only when nothing was sent
                self._unsent(pending, found)
            raise

    def _unsent(self, pending: list[Queued], found: Settled | None, *, but: int | None = None) -> None:
        """Queues the writes of a flush that sent nothing again, but the one at ``but`` and those settling found done.

        The writes found done count in :attr:`result`.
        """
        if found is None:
            self._requeue(pending if but is None else [*pending[:but], *pending[but + 1 :]])
            return
        self._requeue(found.pending(pending, but=but))
        self._count(found.result())

    def _count(self, result: BatchWriteResult) -> None:
        """Adds what a flush wrote to :attr:`result`, also when it raises."""
        self.result += result

    def _requeue(self, entries: list[Queued]) -> None:
        """Puts writes that were not sent back ahead of those queued since."""
        self._pending = [*entries, *self._pending]
        self._instances = {id(entry.target) for entry in self._pending}

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        if exc_type is None:
            await self.flush()
