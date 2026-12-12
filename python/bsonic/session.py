"""Sessions and transactions: operations that see each other's writes, and writes applied together.

::

    async with client.start_session() as session:  # causally consistent
        await users.insert_one({"email": "ada@example.com"}, session=session)
        ada = await users.find_one({"email": "ada@example.com"}, session=session)


    async def transfer(session: bsonic.Session) -> None:
        await accounts.update_one({"_id": {"$eq": source}}, {"$inc": {"balance": -amount}}, session=session)
        await accounts.update_one({"_id": {"$eq": target}}, {"$inc": {"balance": amount}}, session=session)


    await client.run_transaction(transfer)  # retried as MongoDB's drivers retry transactions

Transactions need a replica set or a sharded cluster: on a standalone server they raise
:class:`~bsonic.errors.UnsupportedTopologyError`. See ``docs/guides/transactions-and-sessions.md``.
"""

from __future__ import annotations

import asyncio
import contextlib
import random
import warnings
from typing import TYPE_CHECKING, Any, Literal, Self, override

from bsonic._core import ValidationError
from bsonic._utils import seconds
from bsonic.errors import BsonicError, TransactionConflictError, WriteOutcomeUnknownError
from bsonic.events import EventKind

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Generator
    from datetime import timedelta
    from types import TracebackType

    from bsonic._core import CoreSession
    from bsonic.client import Client
    from bsonic.concerns import WriteConcern
    from bsonic.models import _Persistence
    from bsonic.repository import Repository

__all__ = ["DEFAULT_TRANSACTION_TIMEOUT", "Session", "SessionTransaction", "TransactionReadConcern"]

#: The read concerns a transaction may have: what its reads see.
type TransactionReadConcern = Literal["snapshot", "majority", "local"]

#: How long :meth:`Session.run_transaction` retries a transaction, in seconds: 120, as MongoDB's
#: drivers do.
DEFAULT_TRANSACTION_TIMEOUT = 120.0

#: The read concerns a transaction may have.
_TRANSACTION_READ_CONCERNS = ("snapshot", "majority", "local")

#: MongoDB aborted the transaction: running it again from its start is safe.
_TRANSIENT = "TransientTransactionError"
#: The commit's outcome is open: committing again is safe.
_UNKNOWN_COMMIT = "UnknownTransactionCommitResult"
#: The server's time limit ran out (``MaxTimeMSExpired``): for a commit, ``max_commit_time``.
_MAX_TIME_EXPIRED = 50

# Waits between attempts (as MongoDB's drivers wait): a random fraction of 5 ms * 1.5**attempt,
# at most 500 ms, so that transactions that conflicted do not meet again at once.
_BACKOFF_INITIAL = 0.005
_BACKOFF_GROWTH = 1.5
_BACKOFF_MAX = 0.5


def _ended() -> ValidationError:
    error = ValidationError("the session has ended: start a new session")
    error.message = "the session has ended: start a new session"
    return error


def _consume(future: asyncio.Future[Any]) -> None:
    """Retrieves the outcome of a call nobody awaits (so that asyncio does not report it)."""
    if not future.cancelled():
        future.exception()


def _backoff(attempt: int) -> float:
    """How long to wait before attempt ``attempt + 1``, in seconds."""
    return random.random() * min(_BACKOFF_INITIAL * _BACKOFF_GROWTH**attempt, _BACKOFF_MAX)  # noqa: S311


def _derived[E: BsonicError](kind: type[E], message: str, cause: BsonicError) -> E:
    """An error of ``kind`` that carries ``cause``'s code, labels and details."""
    error = kind(message)
    error.message = message
    error.operation = cause.operation
    error.code = cause.code
    error.code_name = cause.code_name
    error.labels = cause.labels
    error.details = cause.details
    return error


class Session:
    """A session of a :class:`~bsonic.Client`: operations that see each other's writes, in order.

    A session runs one transaction at a time.
    Start one with :meth:`Client.start_session() <bsonic.Client.start_session>` and pass it to
    operations as ``session=``. It is causally consistent by default, as with MongoDB's drivers: a
    read sees the session's earlier writes, whichever member of the replica set serves it. A
    snapshot session (``snapshot=True``) reads all its data as of one point in time.

    A session runs one operation at a time: an operation given a session that another one is
    using raises :class:`~bsonic.errors.ValidationError` at once. Await each operation (and each
    batch of a cursor opened in the session) before the next, and give tasks that run
    concurrently sessions of their own.

    Nothing is sent until the first operation; the session ends at the end of ``async with``, or
    with :meth:`end` (or when it is garbage collected), and a transaction still in progress then is
    aborted::

        async with client.start_session() as session:
            await session.run_transaction(transfer)
    """

    __slots__ = (
        "_after_commit",
        "_causal_consistency",
        "_client",
        "_ended",
        "_left",
        "_native",
        "_repositories",
        "_snapshot",
        "_transaction_outer",
        "_transaction_span",
        "_transactions",
        "_unknown_commit",
    )

    def __init__(self, client: Client, *, causal_consistency: bool, snapshot: bool) -> None:
        self._client = client
        self._causal_consistency = causal_consistency
        self._snapshot = snapshot
        self._native: CoreSession | None = None
        self._ended = False
        # How many transactions it started (run_transaction()'s attempts too): which one a
        # SessionTransaction started.
        self._transactions = 0
        # A cursor's batch that a cancelled read left in flight: it holds the session until it
        # comes, and the next operation waits for it (a session runs one operation at a time).
        self._left: asyncio.Task[Any] | None = None
        # The OpenTelemetry span of the current (or last) transaction, and the span that was
        # current when it started (see `bsonic.client._transaction_parent`).
        self._transaction_span: Any = None
        self._transaction_outer: Any = None
        # Its repositories (`model()`), built on first use.
        self._repositories: dict[type, Repository[Any]] = {}
        # What runs once the current transaction commits (bsonic's own effects outside the
        # database: the files of deleted documents, ADR 0058), dropped when it does not, and
        # reported abandoned when its commit's outcome stays unknown.
        self._after_commit: list[tuple[Callable[[], Awaitable[None]], Callable[[BaseException, bool], None]]] = []
        # The error of a commit_transaction() whose outcome is unknown: a commit again may still
        # run what waits for it; when none does, what waits is reported abandoned with it.
        self._unknown_commit: BaseException | None = None

    @override
    def __repr__(self) -> str:
        if self._ended:
            state = "ended"
        elif self.in_transaction:
            state = "in a transaction"
        else:
            state = "snapshot" if self._snapshot else "causally consistent" if self._causal_consistency else "open"
        return f"<bsonic.Session {state}>"

    @property
    def client(self) -> Client:
        """The client that started the session."""
        return self._client

    @property
    def causal_consistency(self) -> bool:
        """Whether reads see the session's earlier writes, in order."""
        return self._causal_consistency

    @property
    def snapshot(self) -> bool:
        """Whether this is a snapshot session (reads only, all as of one point in time)."""
        return self._snapshot

    @property
    def in_transaction(self) -> bool:
        """Whether a transaction is in progress: started, and neither committed nor aborted.

        Once a commit is sent, the transaction is no longer in progress, whatever its outcome.
        """
        native = self._native
        return native is not None and native.in_transaction

    @property
    def ended(self) -> bool:
        """Whether the session has ended."""
        return self._ended

    def model[M: _Persistence](self, model: type[M], /) -> Repository[M]:
        """The typed operations of a model in this session: a :class:`~bsonic.Repository`.

        Its reads and writes run in the session, and in its transaction when one is in
        progress; the instances it reads or writes are bound to it until the session ends, and
        to the client's repository afterwards. Built on first use, without I/O::

            async def transfer(session: bsonic.Session) -> None:
                source = await session.model(Account).get(source_id)  # in the transaction
                ...
                await source.update(Account.balance.decrement(amount))  # in the transaction too

        Raises:
            TypeError: ``model`` is not a model class with a collection.
            ValueError: The session has ended.
        """
        if self._ended:
            raise ValueError(f"model({getattr(model, '__name__', model)!r}): the session has ended; start another one")
        try:
            return self._repositories[model]
        except (KeyError, TypeError):  # not built yet, or not a class
            pass
        from bsonic.repository import _repository_class

        built = _repository_class(model)(self, model)
        return self._repositories.setdefault(model, built)

    def _leave(self, fetch: asyncio.Task[Any] | None) -> None:
        """Has the next operation wait for ``fetch``, a cursor's batch that a cancelled read left in flight."""
        if fetch is not None:
            self._left = fetch

    async def _settle(self) -> None:
        """Waits for the batch that a cancelled read left in flight, if any (a cursor's next read takes it)."""
        left = self._left
        if left is None:
            return
        if not left.done() and left.get_loop() is asyncio.get_running_loop():
            await asyncio.wait((left,))
        if self._left is left:
            self._left = None

    async def _core_session(self, client: Client) -> CoreSession:
        """The native session, started on first use. Refuses another client's session."""
        if client is not self._client:
            raise ValueError("the session was started by another client: use it with the client that started it")
        if self._left is not None:
            await self._settle()
        native = self._native
        if native is not None and not self._ended:
            return native
        if self._ended:
            raise _ended()
        core = client._core_client or await client._core()
        created = await client._run(
            core.start_session(causal_consistency=self._causal_consistency, snapshot=self._snapshot or None)
        )
        if self._native is None and not self._ended:
            self._native = created
        else:  # another task started it meanwhile, or it ended
            await created.end()
        if self._ended or self._native is None:
            raise _ended()
        return self._native

    # ---- transactions ---------------------------------------------------------------------

    def _transaction_options(
        self,
        read_concern: TransactionReadConcern,
        write_concern: WriteConcern | None,
        max_commit_time: float | timedelta | None,
    ) -> dict[str, Any]:
        from bsonic.concerns import WriteConcern

        if self._snapshot:
            raise ValueError("a snapshot session runs no transactions: start a session without snapshot=True")
        if read_concern not in _TRANSACTION_READ_CONCERNS:
            raise ValueError(
                f"a transaction's read_concern is one of {', '.join(map(repr, _TRANSACTION_READ_CONCERNS))}, "
                f"got {read_concern!r}"
            )
        if write_concern is not None and not isinstance(write_concern, WriteConcern):
            raise TypeError(f"write_concern must be a WriteConcern, got {type(write_concern).__name__}")
        return {
            "read_concern": read_concern,
            "write_concern": None if write_concern is None else write_concern.to_core(),
            "max_commit_time": seconds(max_commit_time, "max_commit_time"),
        }

    def start_transaction(
        self,
        *,
        read_concern: TransactionReadConcern = "snapshot",
        write_concern: WriteConcern | None = None,
        max_commit_time: float | timedelta | None = None,
    ) -> SessionTransaction:
        """Starts a transaction: the session's operations until the commit are applied together.

        Until :meth:`commit_transaction` (or :meth:`abort_transaction`), they are applied
        together, or not at all.
        :meth:`run_transaction` starts, commits and retries transactions as MongoDB recommends;
        use these methods when you need to control each step. Reads in a transaction see its
        snapshot and its own writes, and go to the primary.

        Await it (``await session.start_transaction()``), or use it as an async context manager,
        as PyMongo's: ``async with session.start_transaction():`` starts the transaction, commits
        it when the block ends, and aborts it when the block raises (a commit or an abort in the
        block ends it there). A failed commit is not retried: check ``error.labels``, as with
        :meth:`commit_transaction`. Awaiting it returns the same context manager, so that
        ``async with await session.start_transaction():`` (PyMongo's async API) works too.

        Args:
            read_concern: What the transaction's reads see: ``"snapshot"`` (the default: one
                point in time, majority-committed), ``"majority"`` or ``"local"``.
            write_concern: How the commit is acknowledged (default: the client's, else
                MongoDB's, ``"majority"``). Operations in a transaction take none of their own.
            max_commit_time: The server's time limit for the commit (seconds or ``timedelta``).

        Raises:
            UnsupportedTopologyError: The client is connected to a standalone server (or, when
                it has not found out yet, the transaction's first operation raises it).
            ValidationError: A transaction is in progress already, or the session has ended (when
                it is awaited or entered).
            ValueError: An invalid option, or a snapshot session (when it is called).
            TypeError: An option of the wrong type (when it is called).
        """
        options = self._transaction_options(read_concern, write_concern, max_commit_time)
        return SessionTransaction(self, options)

    async def _start_transaction(self, options: dict[str, Any]) -> None:
        native = await self._core_session(self._client)
        await self._client._run(native.start_transaction(**options))
        self._transactions += 1
        self._drop_after_commit()
        self._begin_span()

    def _begin_span(self) -> Any:
        """Starts the ``transaction`` span (when tracing) of the transaction that just started."""
        recorder = self._client._recorder
        self._end_span("replaced")
        if recorder.recording_tracer() is None:
            self._transaction_span = self._transaction_outer = None
            return None
        self._transaction_outer = recorder.current_span()
        self._transaction_span = span = recorder.start_internal("transaction")
        return span

    def _end_span(self, outcome: str, error: BaseException | None = None) -> None:
        """Ends the transaction's span with its outcome (``committed``, ``aborted``, ...)."""
        span = self._transaction_span
        # Operations after the transaction are not its children.
        self._transaction_span = self._transaction_outer = None
        if span is None or not span.is_recording():
            return
        span.set_attribute("bsonic.transaction.outcome", outcome)
        if error is not None:
            self._client._recorder.fail(span, "transaction", error)
        span.end()

    async def _commit_native(self, native: CoreSession) -> None:
        """Sends the commit (an operation of its own), and ends the transaction's span."""
        try:
            await self._client._call(
                "commit_transaction", None, lambda stats: native.commit_transaction(stats=stats), session=self
            )
        except BaseException as error:
            self._end_span("failed", error)
            if isinstance(error, asyncio.CancelledError):  # (the commit runs to its end, unseen)
                self._abandon_after_commit(error)
            elif isinstance(error, BsonicError) and _UNKNOWN_COMMIT in error.labels:
                self._unknown_commit = error  # a commit again may settle it (see _drop_after_commit)
            elif isinstance(error, BsonicError) and _TRANSIENT in error.labels:
                self._unknown_commit = None  # MongoDB aborted it: nothing was applied, nor is to run
                self._after_commit = []
            raise
        self._unknown_commit = None
        self._end_span("committed")
        await self._committed()

    def _on_commit(
        self, effect: Callable[[], Awaitable[None]], abandoned: Callable[[BaseException, bool], None]
    ) -> None:
        """Runs ``effect`` once the transaction in progress commits (not when it aborts).

        For bsonic's effects outside the database that must follow the commit: ``effect`` reports
        its own failures (it never raises but a cancellation), and ``abandoned(error, unknown)``
        reports that it never ran: ``unknown=False`` when a cancellation of an effect before it
        stopped them after the commit, ``True`` when the commit's outcome stays unknown (``error``
        ended it: no answer, or a cancellation), so that the transaction may have been applied.
        """
        self._after_commit.append((effect, abandoned))

    def _abandon_after_commit(self, error: BaseException) -> None:
        """Reports what waited for a commit whose outcome stays unknown (``error`` ended it) abandoned."""
        effects, self._after_commit = self._after_commit, []
        self._unknown_commit = None
        for _, abandoned in effects:
            abandoned(error, True)

    def _drop_after_commit(self) -> None:
        """Drops what waited for the last transaction's commit: as it ends, or another one starts.

        Nothing ran it: the transaction was aborted, or its commit's outcome stayed unknown, which
        reports it abandoned (a commit again after an unknown outcome runs it).
        """
        unknown = self._unknown_commit
        if unknown is not None and self._after_commit:
            self._abandon_after_commit(unknown)
        self._after_commit = []
        self._unknown_commit = None

    async def _committed(self) -> None:
        """Runs what waited for the commit that just succeeded (:meth:`_on_commit`), in order.

        A cancellation stops them: the effects after the one it reached report that they never ran.
        """
        effects = self._after_commit
        if not effects:
            return
        self._after_commit = []
        for index, (effect, _) in enumerate(effects):
            try:
                await effect()
            except asyncio.CancelledError as error:
                for _, abandoned in effects[index + 1 :]:
                    abandoned(error, False)
                raise

    async def _abort_native(self, native: CoreSession) -> None:
        """Sends the abort (an operation of its own), and ends the transaction's span."""
        try:
            await self._client._call(
                "abort_transaction", None, lambda stats: native.abort_transaction(stats=stats), session=self
            )
        finally:
            self._end_span("aborted")

    async def commit_transaction(self) -> None:
        """Commits the transaction: its writes are applied together.

        The commit runs to its end even when the task awaiting it is cancelled. An error labelled
        ``UnknownTransactionCommitResult`` (``"UnknownTransactionCommitResult" in error.labels``)
        leaves the outcome open: commit again, which applies the transaction at most once. One
        labelled ``TransientTransactionError`` means that MongoDB aborted the transaction.

        Raises:
            ValidationError: No transaction was started, or it was aborted.
        """
        native = await self._core_session(self._client)
        await self._commit_native(native)

    async def abort_transaction(self) -> None:
        """Aborts the transaction: its writes are discarded.

        Waits for the operation using the session, if any; runs to its end even when the task
        awaiting it is cancelled.

        Raises:
            ValidationError: No transaction was started, or its commit was sent.
        """
        native = await self._core_session(self._client)
        await self._abort_native(native)

    def _abort_in_background(self) -> None:
        """Starts aborting the transaction without waiting (a cancelled task must not wait)."""
        native = self._native
        if native is None or not native.in_transaction:
            return
        self._end_span("aborted")
        future = asyncio.ensure_future(native.abort_transaction())
        future.add_done_callback(_consume)

    async def run_transaction[R](
        self,
        function: Callable[[Session], Awaitable[R]],
        /,
        *,
        timeout: float | timedelta = DEFAULT_TRANSACTION_TIMEOUT,
        read_concern: TransactionReadConcern = "snapshot",
        write_concern: WriteConcern | None = None,
        max_commit_time: float | timedelta | None = None,
    ) -> R:
        """Runs ``function`` in a transaction and commits it, retrying as MongoDB recommends.

        ``function`` receives this session, to pass to its operations as ``session=``; its other
        arguments come from a closure or a lambda. It may run more than once, so it must not have
        effects outside the database. Its result is returned once the commit succeeded.

        Retries follow MongoDB's drivers, for up to ``timeout`` seconds after the first attempt:

        - When ``function`` raises an error labelled ``TransientTransactionError`` (MongoDB
          aborted the transaction: a write conflict, a failover), the transaction is aborted and
          ``function`` runs again in a new one. Any other exception aborts the transaction and is
          raised.
        - When the commit fails with ``TransientTransactionError``, ``function`` runs again.
        - When the commit's outcome is unknown (``UnknownTransactionCommitResult``: no answer,
          a failover), only the commit is sent again (after a short wait, as between attempts),
          which applies the transaction at most once.
          ``function`` never runs again after that: when the outcome is still unknown at the end,
          :class:`~bsonic.errors.WriteOutcomeUnknownError` is raised.

        If ``function`` commits or aborts the transaction itself, its result is returned as is.
        A ``transaction.retry`` event reports each retry. Cancelling the task aborts the
        transaction; a commit already sent finishes.

        Example::

            async def transfer(session: bsonic.Session) -> int:
                source = await accounts.find_one({"_id": {"$eq": source_id}}, session=session)
                if source is None or source["balance"] < amount:
                    raise InsufficientFunds(source_id)  # aborts, and is raised
                await accounts.update_one({"_id": {"$eq": source_id}}, {"$inc": {"balance": -amount}}, session=session)
                await accounts.update_one({"_id": {"$eq": target_id}}, {"$inc": {"balance": amount}}, session=session)
                return source["balance"] - amount


            balance = await session.run_transaction(transfer)

        Args:
            function: An async function of the session.
            timeout: How long to retry, in seconds or as a ``timedelta`` (default 120): no attempt
                starts and no commit is sent again after it. It does not interrupt an attempt
                (the client's ``timeout`` limits each operation).
            read_concern: The transactions' read concern (see :meth:`start_transaction`).
            write_concern: The commit's write concern (see :meth:`start_transaction`).
            max_commit_time: The server's time limit for each commit.

        Returns:
            What ``function`` returned.

        Raises:
            TransactionConflictError: MongoDB aborted the transaction on every attempt until
                ``timeout`` (nothing was applied; ``.retryable``).
            WriteOutcomeUnknownError: The commit's outcome was still unknown at ``timeout``, or
                when an error ended the retries of the commit: the transaction may have been
                applied (not ``.retryable``).
            UnsupportedTopologyError: The client is connected to a standalone server.
        """
        limit = seconds(timeout, "timeout")
        options = self._transaction_options(read_concern, write_concern, max_commit_time)
        if not callable(function):
            raise TypeError(f"run_transaction() takes an async function of the session, got {type(function).__name__}")
        recorder = self._client._recorder
        outer = recorder.start_internal("run_transaction")
        try:
            with recorder.use(outer):
                result, attempts = await self._run_attempts(function, options, limit)
        except BaseException as error:
            if outer is not None:
                recorder.fail(outer, "run_transaction", error)
                outer.end()
            raise
        if outer is not None:
            outer.set_attribute("bsonic.transaction.attempts", attempts)
            outer.end()
        return result

    async def _run_attempts[R](
        self, function: Callable[[Session], Awaitable[R]], options: dict[str, Any], limit: float
    ) -> tuple[R, int]:
        """The attempts of :meth:`run_transaction`: the result, and how many transactions ran."""
        loop = asyncio.get_running_loop()
        started = loop.time()
        deadline = started + limit
        attempt = 0
        recorder = self._client._recorder
        while True:
            attempt += 1
            native = await self._core_session(self._client)
            await self._client._run(native.start_transaction(**options))
            self._transactions += 1
            self._drop_after_commit()  # (an earlier attempt's: aborted)
            span = self._begin_span()
            if span is not None:
                span.set_attribute("bsonic.transaction.attempt", attempt)
            with recorder.use(span):
                try:
                    result = await function(self)
                except BaseException as error:
                    if self.in_transaction:
                        if isinstance(error, Exception):
                            await self._abort_quietly(native)
                        else:  # cancelled (or interrupted): abort without waiting
                            self._abort_in_background()
                    self._end_span("aborted")
                    if isinstance(error, BsonicError) and _TRANSIENT in error.labels:
                        await self._before_retry(attempt, error, "transaction", started, deadline, limit)
                        continue
                    raise
                if not self.in_transaction:  # the function committed or aborted it
                    self._drop_after_commit()  # (a commit of its own ran them)
                    return result, attempt
                try:
                    committed = await self._commit(native, attempt, started, deadline, limit)
                except (WriteOutcomeUnknownError, asyncio.CancelledError) as error:
                    # The transaction may have been applied, and nothing runs what waits for its commit.
                    self._abandon_after_commit(error)
                    raise
                if committed:
                    await self._committed()
                    return result, attempt

    async def _commit(self, native: CoreSession, attempt: int, started: float, deadline: float, limit: float) -> bool:
        """Commits, again while the outcome is unknown; ``False`` when the transaction is to run again."""
        loop = asyncio.get_running_loop()
        unknown: BsonicError | None = None
        commits = 0
        while True:
            commits += 1
            try:
                await self._client._call(
                    "commit_transaction", None, lambda stats: native.commit_transaction(stats=stats), session=self
                )
            except BsonicError as error:
                labels = error.labels
                if _UNKNOWN_COMMIT in labels and error.code != _MAX_TIME_EXPIRED:
                    unknown = error
                    backoff = _backoff(commits)
                    if loop.time() + backoff < deadline:
                        self._retry_event(attempt, error, "commit", started)
                        await asyncio.sleep(backoff)
                        continue
                    self._end_span("failed", error)
                    raise _outcome_unknown(error, limit) from error
                self._end_span("failed", error)
                if unknown is None and _TRANSIENT in labels:
                    # MongoDB aborted it: nothing was applied, so nothing waits for this commit (a
                    # cancellation while waiting to run the transaction again leaves no files).
                    self._after_commit = []
                    await self._before_retry(attempt, error, "transaction", started, deadline, limit)
                    return False
                if unknown is not None and _TRANSIENT in labels:
                    # MongoDB now says the transaction was aborted, but an earlier commit got no
                    # answer: bsonic never runs the function again after that.
                    self._after_commit = []  # (nothing was applied)
                    message = (
                        "the transaction's commit got no answer, and when it was sent again MongoDB reported the "
                        "transaction aborted, so nothing was applied; run_transaction() does not run the function "
                        "again after a commit's outcome was unknown: run it again if that is safe"
                    )
                    raise _derived(TransactionConflictError, message, error) from error
                if unknown is not None or _UNKNOWN_COMMIT in labels:
                    raise _outcome_unknown(error, limit) from error
                raise
            self._end_span("committed")
            return True

    async def _abort_quietly(self, native: CoreSession) -> None:
        # The function's error is what the caller needs to see; MongoDB aborts the transaction
        # by itself when the abort does not reach it.
        with contextlib.suppress(BsonicError):
            await self._abort_native(native)

    async def _before_retry(
        self, attempt: int, error: BsonicError, what: str, started: float, deadline: float, limit: float
    ) -> None:
        """Waits before the next attempt, or raises ``TransactionConflictError`` when time is up."""
        loop = asyncio.get_running_loop()
        backoff = _backoff(attempt)
        if loop.time() + backoff >= deadline:
            reason = error.code_name or (f"code {error.code}" if error.code is not None else type(error).__name__)
            attempts = "on its only attempt" if attempt == 1 else f"on each of {attempt} attempts"
            message = (
                f"MongoDB aborted the transaction ({reason}) {attempts} in {limit:g} s, so nothing "
                "was applied; run it again later, or reduce what conflicts with it"
            )
            raise _derived(TransactionConflictError, message, error) from error
        self._retry_event(attempt, error, what, started)
        await asyncio.sleep(backoff)

    def _retry_event(self, attempt: int, error: BsonicError, what: str, started: float) -> None:
        events = self._client.events
        if not events.wants(EventKind.TRANSACTION_RETRY):
            return
        reason = error.code_name or (f"code {error.code}" if error.code is not None else type(error).__name__)
        retry = "the commit" if what == "commit" else "the transaction"
        events.emit(
            EventKind.TRANSACTION_RETRY,
            f"retrying {retry} after {reason} (attempt {attempt})",
            {
                "retry": what,
                "attempt": attempt,
                "error": type(error).__name__,
                "code": error.code,
                "code_name": error.code_name,
                "elapsed": asyncio.get_running_loop().time() - started,
            },
        )

    # ---- lifecycle ------------------------------------------------------------------------

    async def end(self) -> None:
        """Ends the session: aborts its transaction, if one is in progress. Safe to repeat.

        The server's session goes back to the pool, and later operations given this one raise
        :class:`~bsonic.errors.ValidationError`.

        Waits for the operation using the session, if any; runs to its end even when the task
        awaiting it is cancelled.
        """
        if self._ended:
            return
        self._ended = True
        self._repositories.clear()  # instances bound to them go through the client's now
        native = self._native
        self._drop_after_commit()
        if native is not None:
            if native.in_transaction:
                self._end_span("aborted")
            await native.end()

    async def __aenter__(self) -> Self:
        if self._ended:
            raise _ended()
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        await self.end()


class SessionTransaction:
    """A transaction of a session, as :meth:`Session.start_transaction` starts it: await it, or ``async with`` it.

    ``await`` starts the transaction (and returns this object); ``async with`` starts it unless it
    was awaited already, commits it when the block ends and aborts it when the block raises, as
    PyMongo's transaction context does::

        async with client.start_session() as session:
            async with session.start_transaction():
                await orders.insert_one(order, session=session)
                await stock.update_one({"_id": {"$eq": item}}, {"$inc": {"count": -1}}, session=session)

    It is entered once. A transaction that the block committed or aborted itself is left as it
    is. A failed commit is not retried (:meth:`Session.run_transaction` and
    :meth:`Client.transaction() <bsonic.Client.transaction>` retry). Started neither way, it warns when it is garbage
    collected, as a coroutine that was never awaited does: its session's operations would run
    outside any transaction.
    """

    __slots__ = ("_entered", "_options", "_session", "_started", "_which")

    def __init__(self, session: Session, options: dict[str, Any]) -> None:
        self._session = session
        self._options = options
        self._started = False
        self._entered = False
        #: Which of its session's transactions it started (``Session._transactions``).
        self._which = 0

    @override
    def __repr__(self) -> str:
        return f"<bsonic.SessionTransaction of {self._session!r}>"

    def __await__(self) -> Generator[Any, None, Self]:
        return self._start().__await__()

    async def _start(self) -> Self:
        if self._started:
            raise RuntimeError(
                "this transaction was started already: call session.start_transaction() again for another one"
            )
        self._started = True
        await self._session._start_transaction(self._options)
        self._which = self._session._transactions
        return self

    def _current(self) -> bool:
        """Whether the transaction it started is in progress (not one that its session started since)."""
        session = self._session
        return session.in_transaction and session._transactions == self._which

    async def __aenter__(self) -> Self:
        if not self._started:
            await self._start()
        elif not self._current():  # ended since it was awaited (or since its block)
            raise RuntimeError("this transaction has ended: call session.start_transaction() again for another one")
        elif self._entered:  # its inner exit would commit, and the rest of the outer block run outside it
            raise RuntimeError(
                "this transaction's block was entered already: one `async with` for each session.start_transaction()"
            )
        self._entered = True
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        session = self._session
        # Whatever transaction is in progress, as PyMongo's block does: one the block started itself
        # after committing its own is committed (or aborted) too, as in 0.7.0.
        if not session.in_transaction:  # committed or aborted in the block, or the session ended
            return
        if exc is None:
            await session.commit_transaction()
        elif not isinstance(exc, Exception):
            # A cancelled task, or a coroutine closed in the block (GeneratorExit), must not wait.
            session._abort_in_background()
        else:
            # The block's error is what the caller needs to see (as in run_transaction()): MongoDB
            # aborts the transaction by itself when the abort does not reach it.
            native = session._native
            assert native is not None  # (in a transaction)
            await session._abort_quietly(native)

    def __del__(self) -> None:
        if not self._started:
            warnings.warn(
                "session.start_transaction() was neither awaited nor entered, so no transaction started: "
                "`await session.start_transaction()`, or `async with session.start_transaction():`",
                RuntimeWarning,
                stacklevel=1,
            )


def _outcome_unknown(error: BsonicError, limit: float) -> WriteOutcomeUnknownError:
    reason = error.code_name or (f"code {error.code}" if error.code is not None else type(error).__name__)
    message = (
        f"the transaction's commit got no answer that says whether it was applied ({reason}), and committing "
        f"again did not settle it (run_transaction() retries for {limit:g} s): the transaction may have been "
        "applied, so it is not run again; check its writes before running it again"
    )
    return _derived(WriteOutcomeUnknownError, message, error)
