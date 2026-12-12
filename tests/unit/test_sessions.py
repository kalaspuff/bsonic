"""Sessions and the transaction runner without a server: MongoDB's retry rules, on a scripted session."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import pytest

import bsonic
from bsonic import errors

#: Nothing listens on port 1: nothing in these tests connects.
UNREACHABLE = "mongodb://127.0.0.1:1/"
TRANSIENT = "TransientTransactionError"
UNKNOWN = "UnknownTransactionCommitResult"


def failure[E: bsonic.BsonicError](
    kind: type[E], *labels: str, code: int | None = None, code_name: str | None = None
) -> E:
    error = kind("scripted")
    error.message = "scripted"
    error.labels = labels
    error.code = code
    error.code_name = code_name
    return error


class ScriptedSession:
    """Stands in for the native session: records the calls, and fails commits as scripted."""

    def __init__(self, *commits: BaseException | None) -> None:
        self.in_transaction = False
        self.commits = list(commits)
        self.calls: list[str] = []
        self.options: dict[str, Any] = {}
        self.ended = False

    async def start_transaction(self, **options: Any) -> None:
        assert not self.in_transaction, "a transaction is in progress already"
        self.calls.append("start")
        self.options = options
        self.in_transaction = True

    async def commit_transaction(self, *, stats: object = None) -> None:
        self.calls.append("commit")
        self.in_transaction = False
        if self.commits and (error := self.commits.pop(0)) is not None:
            raise error

    async def abort_transaction(self, *, stats: object = None) -> None:
        self.calls.append("abort")
        self.in_transaction = False

    async def end(self) -> None:
        self.calls.append("end")
        self.ended = True


def scripted(*commits: BaseException | None) -> tuple[bsonic.Client, bsonic.Session, ScriptedSession]:
    client = bsonic.Client(UNREACHABLE)
    session = client.start_session()
    native = ScriptedSession(*commits)
    session._native = native  # type: ignore[assignment]
    return client, session, native


class Function:
    """A transaction's function that raises the scripted errors, one per run, then returns."""

    def __init__(self, *errors: BaseException) -> None:
        self.errors = list(errors)
        self.runs = 0
        self.sessions: list[bsonic.Session] = []

    async def __call__(self, session: bsonic.Session) -> str:
        self.runs += 1
        self.sessions.append(session)
        assert session.in_transaction
        if self.errors:
            raise self.errors.pop(0)
        return f"run {self.runs}"


async def test_run_transaction_commits_and_returns_the_result() -> None:
    _, session, native = scripted()
    function = Function()
    assert await session.run_transaction(function) == "run 1"
    assert native.calls == ["start", "commit"]
    assert function.sessions == [session]
    assert native.options == {"read_concern": "snapshot", "write_concern": None, "max_commit_time": None}


async def test_options_reach_the_transaction() -> None:
    _, session, native = scripted()
    write_concern = bsonic.WriteConcern(w="majority", journal=True)
    await session.run_transaction(
        Function(), read_concern="majority", write_concern=write_concern, max_commit_time=timedelta(seconds=2)
    )
    assert native.options == {
        "read_concern": "majority",
        "write_concern": write_concern.to_core(),
        "max_commit_time": 2.0,
    }


async def test_a_transient_error_runs_the_function_again() -> None:
    client, session, native = scripted()
    retries: list[bsonic.Event] = []
    client.on("transaction.retry", retries.append)
    function = Function(failure(errors.CommandError, TRANSIENT, code=112, code_name="WriteConflict"))
    assert await session.run_transaction(function) == "run 2"
    assert native.calls == ["start", "abort", "start", "commit"]
    assert [event.fields["retry"] for event in retries] == ["transaction"]
    assert retries[0].fields["attempt"] == 1
    assert retries[0].fields["code"] == 112
    assert retries[0].fields["code_name"] == "WriteConflict"
    assert retries[0].fields["error"] == "CommandError"
    assert retries[0].message == "retrying the transaction after WriteConflict (attempt 1)"


async def test_other_errors_abort_and_are_raised() -> None:
    _, session, native = scripted()
    function = Function(LookupError("no such account"))
    with pytest.raises(LookupError, match="no such account"):
        await session.run_transaction(function)
    assert native.calls == ["start", "abort"]
    assert function.runs == 1
    # A server error without the label is not retried either.
    function = Function(failure(errors.CommandError, code=2, code_name="BadValue"))
    with pytest.raises(errors.CommandError):
        await session.run_transaction(function)
    assert function.runs == 1


async def test_a_transient_commit_error_runs_the_function_again() -> None:
    _, session, native = scripted(failure(errors.CommandError, TRANSIENT, code=251, code_name="NoSuchTransaction"))
    function = Function()
    assert await session.run_transaction(function) == "run 2"
    assert native.calls == ["start", "commit", "start", "commit"]


async def test_an_unknown_commit_result_commits_again_without_running_the_function() -> None:
    client, session, native = scripted(failure(errors.NetworkError, UNKNOWN), failure(errors.NetworkError, UNKNOWN))
    retries: list[bsonic.Event] = []
    client.on("transaction.retry", retries.append)
    function = Function()
    assert await session.run_transaction(function) == "run 1"
    assert native.calls == ["start", "commit", "commit", "commit"]
    assert function.runs == 1
    assert [event.fields["retry"] for event in retries] == ["commit", "commit"]
    assert retries[0].message.startswith("retrying the commit after NetworkError")


async def test_an_outcome_still_unknown_at_the_deadline_raises_write_outcome_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The loop's clock is a fake one that each commit moves on by 20 ms, and the waits between
    # commits are none: the 50 ms deadline passes after a fixed number of commits, however loaded
    # the machine is (a slow runner spent the 50 ms before the second commit).
    clock = [0.0]
    monkeypatch.setattr(asyncio.get_running_loop(), "time", lambda: clock[0])
    monkeypatch.setattr("bsonic.session._backoff", lambda attempt: 0.0)
    unknown = failure(errors.NetworkError, UNKNOWN, code=6, code_name="HostUnreachable")

    class Unanswered(ScriptedSession):
        async def commit_transaction(self, *, stats: object = None) -> None:
            clock[0] += 0.02
            await super().commit_transaction(stats=stats)

    _, session, _ = scripted()
    native = Unanswered(*[unknown] * 1000)
    session._native = native  # type: ignore[assignment]
    function = Function()
    with pytest.raises(errors.WriteOutcomeUnknownError, match="may have been applied") as raised:
        await session.run_transaction(function, timeout=0.05)
    assert function.runs == 1
    assert native.calls.count("start") == 1
    assert native.calls.count("commit") == 3  # at 20 ms and 40 ms it commits again, at 60 ms the deadline has passed
    error = raised.value
    assert not error.retryable
    assert (error.code, error.code_name) == (6, "HostUnreachable")
    assert UNKNOWN in error.labels
    assert isinstance(error.__cause__, errors.NetworkError)


async def test_aborted_after_an_unknown_commit_is_not_run_again() -> None:
    _, session, native = scripted(
        failure(errors.NetworkError, UNKNOWN),
        failure(errors.CommandError, TRANSIENT, code=251, code_name="NoSuchTransaction"),
    )
    function = Function()
    with pytest.raises(errors.TransactionConflictError, match="nothing was applied") as raised:
        await session.run_transaction(function)
    assert function.runs == 1
    assert native.calls == ["start", "commit", "commit"]
    assert raised.value.code == 251
    assert raised.value.retryable


async def test_another_error_after_an_unknown_commit_leaves_the_outcome_unknown() -> None:
    _, session, _ = scripted(failure(errors.NetworkError, UNKNOWN), failure(errors.CommandError, code=8000))
    function = Function()
    with pytest.raises(errors.WriteOutcomeUnknownError) as raised:
        await session.run_transaction(function)
    assert function.runs == 1
    assert raised.value.code == 8000


async def test_the_commit_time_limit_is_not_retried() -> None:
    expired = failure(errors.OperationTimeoutError, UNKNOWN, code=50, code_name="MaxTimeMSExpired")
    _, session, native = scripted(expired)
    function = Function()
    with pytest.raises(errors.WriteOutcomeUnknownError) as raised:
        await session.run_transaction(function, max_commit_time=0.5)
    assert native.calls == ["start", "commit"]
    assert raised.value.code_name == "MaxTimeMSExpired"


async def test_a_commit_error_without_labels_is_raised() -> None:
    _, session, native = scripted(failure(errors.CommandError, code=2, code_name="BadValue"))
    with pytest.raises(errors.CommandError):
        await session.run_transaction(Function())
    assert native.calls == ["start", "commit"]


async def test_conflicts_until_the_deadline_raise_transaction_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    # The loop's clock is a fake one that each run of the function moves on by 20 ms, and the waits
    # between attempts are none: the 50 ms deadline passes after a fixed number of attempts, however
    # loaded the machine is.
    clock = [0.0]
    monkeypatch.setattr(asyncio.get_running_loop(), "time", lambda: clock[0])
    monkeypatch.setattr("bsonic.session._backoff", lambda attempt: 0.0)
    _, session, native = scripted()
    conflict = failure(errors.CommandError, TRANSIENT, code=112, code_name="WriteConflict")

    class Conflicting(Function):
        async def __call__(self, session: bsonic.Session) -> str:
            clock[0] += 0.02
            return await super().__call__(session)

    function = Conflicting(*[conflict] * 10_000)
    with pytest.raises(errors.TransactionConflictError, match=r"WriteConflict.*nothing was applied") as raised:
        await session.run_transaction(function, timeout=0.05)
    assert function.runs == 3  # at 20 ms and 40 ms it tries again, at 60 ms the deadline has passed
    assert "(WriteConflict) on each of 3 attempts in 0.05 s" in str(raised.value)
    assert native.calls.count("start") == function.runs
    assert native.calls.count("commit") == 0
    error = raised.value
    assert error.retryable
    assert (error.code, error.code_name, error.labels) == (112, "WriteConflict", (TRANSIENT,))
    assert error.__cause__ is conflict
    assert not session.in_transaction


async def test_a_conflict_on_the_only_attempt_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    # A first attempt that used up the time limit (a slow primary) is the only one (#604).
    clock = [0.0]
    monkeypatch.setattr(asyncio.get_running_loop(), "time", lambda: clock[0])
    _, session, _ = scripted()
    conflict = failure(errors.CommandError, TRANSIENT, code=112, code_name="WriteConflict")

    class Slow(Function):
        async def __call__(self, session: bsonic.Session) -> str:
            clock[0] += 10.0
            return await super().__call__(session)

    function = Slow(conflict)
    with pytest.raises(errors.TransactionConflictError) as raised:
        await session.run_transaction(function, timeout=10)
    assert function.runs == 1
    assert "MongoDB aborted the transaction (WriteConflict) on its only attempt in 10 s" in str(raised.value)


async def test_a_function_that_commits_itself_is_not_committed_again() -> None:
    _, session, native = scripted()

    async def commits(session: bsonic.Session) -> int:
        await session.commit_transaction()
        return 7

    assert await session.run_transaction(commits) == 7
    assert native.calls == ["start", "commit"]


async def test_cancelling_aborts_the_transaction() -> None:
    _, session, native = scripted()
    started = asyncio.Event()

    async def waits(session: bsonic.Session) -> None:
        started.set()
        await asyncio.Event().wait()

    task = asyncio.ensure_future(session.run_transaction(waits))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)  # the abort runs in the background
    assert native.calls == ["start", "abort"]
    assert not session.in_transaction


async def test_start_transaction_is_awaited_or_an_async_context_manager() -> None:
    _, session, native = scripted()
    started = await session.start_transaction(read_concern="majority")  # as before: started at once
    assert isinstance(started, bsonic.SessionTransaction)
    assert native.calls == ["start"]
    assert native.options["read_concern"] == "majority"
    await session.commit_transaction()
    async with session.start_transaction() as transaction:  # PyMongo's: commits when the block ends
        assert isinstance(transaction, bsonic.SessionTransaction)
        assert session.in_transaction
    assert native.calls == ["start", "commit", "start", "commit"]
    assert not session.in_transaction
    async with await session.start_transaction():  # PyMongo's async API: awaited, then entered
        assert session.in_transaction
    assert native.calls == ["start", "commit", "start", "commit", "start", "commit"]


async def test_start_transaction_as_a_context_manager_aborts_when_the_block_raises() -> None:
    _, session, native = scripted()
    with pytest.raises(LookupError, match="out of stock"):
        async with session.start_transaction():
            raise LookupError("out of stock")
    assert native.calls == ["start", "abort"]
    # A block that ends the transaction itself is left as it is.
    async with session.start_transaction():
        await session.abort_transaction()
    async with session.start_transaction():
        await session.commit_transaction()
    assert native.calls == ["start", "abort", "start", "abort", "start", "commit"]
    # A failed commit is raised, not retried (run_transaction() and client.transaction() retry).
    _, session, native = scripted(failure(errors.CommandError, TRANSIENT, code=112))
    with pytest.raises(errors.CommandError) as caught:
        async with session.start_transaction():
            pass
    assert TRANSIENT in caught.value.labels
    assert native.calls == ["start", "commit"]
    # An abort that fails leaves the block's error to the caller (MongoDB aborts by itself).
    _, session, native = scripted()

    async def unreachable(*, stats: object = None) -> None:
        native.calls.append("abort")
        raise failure(errors.NetworkError)

    native.abort_transaction = unreachable  # type: ignore[method-assign]
    with pytest.raises(LookupError, match="the block's own"):
        async with session.start_transaction():
            raise LookupError("the block's own")
    assert native.calls == ["start", "abort"]


async def test_start_transaction_as_a_context_manager_aborts_without_waiting_when_cancelled() -> None:
    _, session, native = scripted()
    started = asyncio.Event()

    async def waits() -> None:
        async with session.start_transaction():
            started.set()
            await asyncio.Event().wait()

    task = asyncio.ensure_future(waits())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)  # the abort runs in the background
    assert native.calls == ["start", "abort"]
    assert not session.in_transaction


async def test_a_started_transaction_starts_once_and_warns_when_never_started() -> None:
    _, session, native = scripted()
    transaction = session.start_transaction()
    await transaction
    with pytest.raises(RuntimeError, match="this transaction was started already"):
        await transaction
    async with transaction:  # entering what was awaited does not start it again
        pass
    assert native.calls == ["start", "commit"]
    with pytest.raises(RuntimeError, match="this transaction has ended"):  # not a block outside any transaction
        async with transaction:
            pass
    assert native.calls == ["start", "commit"]
    forgotten = session.start_transaction()
    with pytest.warns(RuntimeWarning, match=r"session\.start_transaction\(\) was neither awaited nor entered"):
        del forgotten  # (gone at once: nothing else refers to it)
    assert native.calls == ["start", "commit"]


async def test_a_transaction_block_is_entered_once() -> None:
    _, session, native = scripted()
    transaction = session.start_transaction()
    async with transaction:
        with pytest.raises(RuntimeError, match="this transaction's block was entered already"):
            async with transaction:  # its exit would commit, and the outer block run outside any transaction
                pass
        assert session.in_transaction
    assert native.calls == ["start", "commit"]
    # Awaited, then ended: entering it does not take the session's next transaction for its own.
    awaited = await session.start_transaction()
    await session.commit_transaction()
    await session.start_transaction()
    with pytest.raises(RuntimeError, match="this transaction has ended"):
        async with awaited:
            pass
    assert session.in_transaction
    assert native.calls == ["start", "commit", "start", "commit", "start"]
    await session.abort_transaction()
    # Nor one that run_transaction() started, nor does a handle whose start failed.
    stale = await session.start_transaction()
    await session.commit_transaction()
    failed = session.start_transaction()
    start = native.start_transaction

    async def refused(**options: Any) -> None:
        raise failure(errors.CommandError)

    native.start_transaction = refused  # type: ignore[method-assign]
    with pytest.raises(errors.CommandError):
        await failed
    native.start_transaction = start  # type: ignore[method-assign]

    async def enters(session: bsonic.Session) -> None:
        for handle in (stale, failed):
            with pytest.raises(RuntimeError, match=r"this transaction (has ended|was started already)"):
                async with handle:
                    pass
        assert session.in_transaction

    await session.run_transaction(enters)
    assert native.calls[-2:] == ["start", "commit"]


async def test_a_transaction_block_commits_the_transaction_it_restarted() -> None:
    # As PyMongo's block and 0.7.0 do: the exit commits whatever transaction is in progress.
    _, session, native = scripted()
    async with session.start_transaction():
        await session.commit_transaction()
        await session.start_transaction()
    assert not session.in_transaction
    assert native.calls == ["start", "commit", "start", "commit"]

    async def restarts_and_fails() -> None:
        async with session.start_transaction():
            await session.abort_transaction()
            await session.start_transaction()
            raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        await restarts_and_fails()
    assert not session.in_transaction
    assert native.calls[4:] == ["start", "abort", "start", "abort"]


async def test_a_transaction_block_closed_with_its_coroutine_aborts_without_waiting() -> None:
    # A coroutine closed in the block (GeneratorExit: a task's coroutine collected, or close()) must
    # not await, as run_transaction() does not.
    _, session, native = scripted()
    started = asyncio.Event()
    abort = native.abort_transaction

    async def suspends(*, stats: object = None) -> None:
        await asyncio.sleep(0)  # (as a request does)
        await abort(stats=stats)

    native.abort_transaction = suspends  # type: ignore[method-assign]

    async def waits() -> None:
        async with session.start_transaction():
            started.set()
            await asyncio.Event().wait()

    coroutine = waits()
    task = asyncio.ensure_future(coroutine)
    await started.wait()
    coroutine.close()  # no "coroutine ignored GeneratorExit"
    task.cancel()
    for _ in range(3):
        await asyncio.sleep(0)  # the abort runs in the background
    assert native.calls == ["start", "abort"]
    assert not session.in_transaction


async def test_invalid_arguments_are_refused_before_anything_starts() -> None:
    _, session, native = scripted()
    with pytest.raises(ValueError, match="read_concern is one of 'snapshot', 'majority', 'local'"):
        await session.run_transaction(Function(), read_concern="linearizable")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="write_concern must be a WriteConcern"):
        await session.run_transaction(Function(), write_concern={"w": 1})  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="takes an async function"):
        await session.run_transaction(42)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="timeout"):
        await session.run_transaction(Function(), timeout=-1)
    with pytest.raises(ValueError, match="read_concern"):
        session.start_transaction(read_concern="available")  # type: ignore[arg-type]  # refused when called
    assert native.calls == []


async def test_a_snapshot_session_runs_no_transactions() -> None:
    client = bsonic.Client(UNREACHABLE)
    session = client.start_session(snapshot=True)
    assert session.snapshot
    assert not session.causal_consistency
    with pytest.raises(ValueError, match="a snapshot session runs no transactions"):
        await session.run_transaction(Function())
    with pytest.raises(ValueError, match="a snapshot session runs no transactions"):
        await session.start_transaction()


def test_start_session_checks_its_options() -> None:
    client = bsonic.Client(UNREACHABLE)
    session = client.start_session()
    assert session.client is client
    assert session.causal_consistency
    assert not session.snapshot
    assert not session.in_transaction
    assert not session.ended
    assert repr(session) == "<bsonic.Session causally consistent>"
    assert not client.start_session(causal_consistency=False).causal_consistency
    with pytest.raises(ValueError, match="a snapshot session is not causally consistent"):
        client.start_session(snapshot=True, causal_consistency=True)
    with pytest.raises(TypeError, match="causal_consistency must be a bool"):
        client.start_session(causal_consistency=1)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="snapshot must be a bool"):
        client.start_session(snapshot="yes")  # type: ignore[arg-type]


async def test_a_closed_client_starts_no_session() -> None:
    client = bsonic.Client(UNREACHABLE)
    await client.close()
    with pytest.raises(bsonic.ShutdownError):
        client.start_session()


async def test_sessions_are_checked_before_anything_is_sent() -> None:
    client = bsonic.Client(UNREACHABLE)
    other = bsonic.Client(UNREACHABLE)
    collection = client["app"]["users"]
    foreign = other.start_session()
    with pytest.raises(ValueError, match="started by another client"):
        collection.find({}, session=foreign)
    with pytest.raises(ValueError, match="started by another client"):
        collection.aggregate_raw_batches([], session=foreign)
    with pytest.raises(ValueError, match="started by another client"):
        await collection.insert_one({}, session=foreign)
    with pytest.raises(TypeError, match=r"session must be a bsonic\.Session"):
        await collection.count_documents({}, session=object())  # type: ignore[arg-type]
    assert client.metrics().calls == 0


async def test_an_ended_session_is_refused() -> None:
    client, session, native = scripted()
    async with session:
        pass
    assert session.ended
    assert native.ended
    assert repr(session) == "<bsonic.Session ended>"
    await session.end()  # again: nothing happens
    assert native.calls == ["end"]
    with pytest.raises(bsonic.ValidationError, match="the session has ended"):
        await session.start_transaction()
    with pytest.raises(bsonic.ValidationError, match="the session has ended"):
        await client["app"]["users"].insert_one({}, session=session)
    with pytest.raises(bsonic.ValidationError, match="the session has ended"):
        async with session:
            pass


async def test_a_session_that_never_ran_an_operation_ends_without_sending_anything() -> None:
    client = bsonic.Client(UNREACHABLE)
    async with client.start_session() as session:
        assert repr(session) == "<bsonic.Session causally consistent>"
    assert session.ended
    assert client.metrics().calls == 0
