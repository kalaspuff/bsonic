"""Middleware and the operation path of a client, around a stand-in for the native call (no server)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

import pytest

import bsonic
from bsonic import _core, telemetry


class Native:
    """A native call that records the ``stats`` it was given, and returns or raises."""

    def __init__(self, result: Any = "done", error: BaseException | None = None) -> None:
        self.result = result
        self.error = error
        self.calls: list[Any] = []

    async def __call__(self, stats: Any) -> Any:
        self.calls.append(stats)
        if self.error is not None:
            raise self.error
        return self.result


@pytest.fixture
def client() -> bsonic.Client:
    # Never connects: the operations below run a stand-in.
    return bsonic.Client("mongodb://db.invalid", telemetry=None)


async def test_without_observers_the_call_gets_no_statistics(client: bsonic.Client) -> None:
    native = Native()
    assert await client._call("ping", None, native) == "done"
    assert native.calls == [None]


async def test_a_collector_records_each_operation(client: bsonic.Client) -> None:
    native = Native()
    users = client["app"]["users"]
    with bsonic.collect() as usage:
        await client._call("insert_one", users, native)
        await client._call("command", users.database, native, command="dbStats")
    assert isinstance(native.calls[0], _core.CallStats)
    first, second = usage.records
    assert (first.operation, first.command, first.database, first.collection) == (
        "insert_one",
        "insert",
        "app",
        "users",
    )
    assert (second.operation, second.command, second.database, second.collection) == ("command", "dbStats", "app", None)
    assert first.error is None
    assert first.duration >= 0


async def test_a_failed_operation_is_recorded_and_raised(client: bsonic.Client) -> None:
    error = bsonic.DuplicateKeyError("E11000 duplicate key")
    error.code = 11000
    with bsonic.collect() as usage, pytest.raises(bsonic.DuplicateKeyError):
        await client._call("insert_one", client["app"]["users"], Native(error=error))
    (record,) = usage.records
    assert (record.error, record.code) == ("DuplicateKeyError", 11000)


async def test_middleware_runs_in_the_order_added_around_the_operation(client: bsonic.Client) -> None:
    order: list[str] = []

    def named(name: str) -> bsonic.Middleware:
        async def middleware(request: bsonic.Request, call_next: bsonic.CallNext) -> bsonic.Response:
            order.append(f"{name} before {request.operation}")
            response = await call_next(request)
            order.append(f"{name} after {response.output}")
            return response

        return middleware

    client.use(named("outer"))
    client.use(named("inner"))
    assert await client._call("find_one", client["app"]["users"], Native({"_id": 1})) == {"_id": 1}
    assert order == [
        "outer before find_one",
        "inner before find_one",
        "inner after {'_id': 1}",
        "outer after {'_id': 1}",
    ]


async def test_middleware_sees_the_target_and_the_record(client: bsonic.Client) -> None:
    seen: list[tuple[bsonic.Request, bsonic.Response]] = []

    async def note(request: bsonic.Request, call_next: bsonic.CallNext) -> bsonic.Response:
        response = await call_next(request)
        seen.append((request, response))
        return response

    client.use(note)
    users = client["app"]["users"]
    users._model = dict  # as a repository names its model
    await client._call("update_one", users.with_options(write_concern=bsonic.WriteConcern(w=1)), Native((1, 1, None)))
    ((request, response),) = seen
    assert (request.operation, request.command, request.database, request.collection) == (
        "update_one",
        "update",
        "app",
        "users",
    )
    assert request.model is dict
    assert request.session is None
    assert response.output == (1, 1, None)
    assert response.record.operation == "update_one"
    assert response.record.model == "dict"


async def test_a_response_repr_leaves_out_its_documents(client: bsonic.Client) -> None:
    # A middleware that logs the response must not log what the operation returned.
    seen: list[bsonic.Response] = []

    async def note(request: bsonic.Request, call_next: bsonic.CallNext) -> bsonic.Response:
        response = await call_next(request)
        seen.append(response)
        return response

    client.use(note)
    await client._call("find_one", client["app"]["users"], Native({"email": "s3ntinel"}))
    [response] = seen
    assert response.output == {"email": "s3ntinel"}
    assert "s3ntinel" not in repr(response)
    assert "record=OperationRecord(" in repr(response)


async def test_middleware_can_refuse_an_operation_before_it_is_sent(client: bsonic.Client) -> None:
    async def read_only(request: bsonic.Request, call_next: bsonic.CallNext) -> bsonic.Response:
        if request.command in {"insert", "update", "delete", "findAndModify"}:
            raise PermissionError(f"{request.operation} on {request.collection} is not allowed")
        return await call_next(request)

    client.use(read_only)
    native = Native()
    with bsonic.collect() as usage, pytest.raises(PermissionError, match="delete_many on users is not allowed"):
        await client._call("delete_many", client["app"]["users"], native)
    assert native.calls == []
    assert usage.records == []
    await client._call("find_one", client["app"]["users"], native)
    assert len(native.calls) == 1


async def test_middleware_that_calls_next_again_sends_the_operation_again(client: bsonic.Client) -> None:
    async def twice(request: bsonic.Request, call_next: bsonic.CallNext) -> bsonic.Response:
        await call_next(request)
        return await call_next(request)

    client.use(twice)
    native = Native()
    with bsonic.collect() as usage:
        await client._call("ping", None, native)
    assert len(native.calls) == 2
    assert usage.calls == 2


async def test_middleware_cannot_send_another_request(client: bsonic.Client) -> None:
    async def rename(request: bsonic.Request, call_next: bsonic.CallNext) -> bsonic.Response:
        return await call_next(bsonic.Request("find", "find", "admin", "users"))

    client.use(rename)
    native = Native()
    with pytest.raises(ValueError, match="middleware must pass call_next\\(\\) the request it was given"):
        await client._call("find", client["app"]["users"], native)
    assert native.calls == []


async def test_middleware_that_returns_no_response_is_named(client: bsonic.Client) -> None:
    async def forgetful(request: bsonic.Request, call_next: bsonic.CallNext) -> bsonic.Response:
        await call_next(request)
        return None  # type: ignore[return-value]

    client.use(forgetful)
    native = Native()
    with pytest.raises(TypeError, match=r"middleware .*forgetful returned NoneType for find, not a Response"):
        await client._call("find", client["app"]["users"], native)
    assert len(native.calls) == 1


async def test_middleware_share_data_in_the_request_context(client: bsonic.Client) -> None:
    async def tag(request: bsonic.Request, call_next: bsonic.CallNext) -> bsonic.Response:
        request.context["tenant"] = "acme"
        return await call_next(request)

    tenants: list[str] = []

    async def read(request: bsonic.Request, call_next: bsonic.CallNext) -> bsonic.Response:
        tenants.append(request.context["tenant"])
        return await call_next(request)

    client.use(tag)
    client.use(read)
    await client._call("ping", None, Native())
    assert tenants == ["acme"]
    request = bsonic.Request("ping", "ping", None, None)
    with pytest.raises(AttributeError):
        request.operation = "drop"  # type: ignore[misc]


async def test_removed_middleware_no_longer_runs(client: bsonic.Client) -> None:
    calls: list[str] = []

    async def counted(request: bsonic.Request, call_next: bsonic.CallNext) -> bsonic.Response:
        calls.append(request.operation)
        return await call_next(request)

    remove = client.use(counted)
    await client._call("ping", None, Native())
    remove()
    remove()  # again: nothing happens
    native = Native()
    await client._call("ping", None, native)
    assert calls == ["ping"]
    assert native.calls == [None]  # nothing observes operations any more


def test_middleware_must_be_callable(client: bsonic.Client) -> None:
    with pytest.raises(TypeError, match="middleware must be an async function of \\(request, call_next\\)"):
        client.use("audit")  # type: ignore[arg-type]


async def test_operation_events_reach_hooks_and_carry_no_values(client: bsonic.Client) -> None:
    events: list[bsonic.Event] = []
    client.events.subscribe("operation.*", events.append)
    await client._call("find_one", client["app"]["users"], Native({"secret": "value"}))
    error = bsonic.DuplicateKeyError('E11000 duplicate key { email: "secret@example.com" }')
    error.code = 11000
    error.code_name = "DuplicateKey"
    with pytest.raises(bsonic.DuplicateKeyError):
        await client._call("insert_one", client["app"]["users"], Native(error=error))
    succeeded, failed = events
    assert succeeded.kind is bsonic.EventKind.OPERATION_SUCCEEDED
    assert succeeded.level == "debug"
    assert succeeded.message.startswith("find_one users took ")
    assert succeeded.fields["operation"] == "find_one"
    assert succeeded.fields["collection"] == "users"
    assert failed.kind is bsonic.EventKind.OPERATION_FAILED
    assert failed.level == "info"
    assert failed.message.startswith("insert_one users failed: DuplicateKeyError (DuplicateKey, code 11000) after ")
    assert failed.fields["code"] == 11000
    assert failed.fields["code_name"] == "DuplicateKey"
    assert "secret" not in repr(events)


async def test_operation_events_are_logged_when_their_level_is_enabled(
    client: bsonic.Client, caplog: pytest.LogCaptureFixture
) -> None:
    native = Native()
    await client._call("ping", None, native)
    assert native.calls == [None]  # bsonic.operation logs nothing at debug by default
    with caplog.at_level(logging.DEBUG, logger="bsonic.operation"):
        await client._call("ping", None, native)
    assert isinstance(native.calls[1], _core.CallStats)
    (logged,) = [record for record in caplog.records if record.name == "bsonic.operation"]
    assert logged.levelno == logging.DEBUG
    assert logged.getMessage().startswith("ping took ")


async def test_cancelling_an_operation_records_it_as_cancelled(client: bsonic.Client) -> None:
    started = asyncio.Event()

    async def blocked(stats: Any) -> None:
        started.set()
        await asyncio.sleep(60)

    with bsonic.collect() as usage:
        task = asyncio.ensure_future(client._call("find_one", client["app"]["users"], blocked))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    (record,) = usage.records
    assert record.error == "CancelledError"


async def cancelled_once_handed_over(
    client: bsonic.Client,
    operation: str,
    target: Any,
    outcome: Any = "an id",
    error: BaseException | None = None,
    writes: int | None = None,
) -> asyncio.Future[Any]:
    """Runs an operation and cancels it once the event loop handed its native call's answer over, before it resumed.

    Returns the native call's future.
    """
    native: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
    task = asyncio.ensure_future(client._call(operation, target, lambda stats: native, writes=writes))
    await asyncio.sleep(0)  # the task awaits its native call
    if error is None:  # the answer: the task's wake-up is scheduled
        native.set_result(outcome)
    else:
        native.set_exception(error)
    task.cancel()  # before the task resumes, as a timer that expires in the same iteration of the loop does
    with pytest.raises(asyncio.CancelledError):
        await task
    return native


@pytest.mark.parametrize("observed", [False, True])
async def test_a_write_cancelled_once_its_answer_was_handed_over_reports_its_outcome(
    client: bsonic.Client, observed: bool
) -> None:
    events: list[bsonic.Event] = []
    client.on("operation.cancelled", events.append)
    users = client["app"]["users"]
    refused = _core.DuplicateKeyError("insert_one: E11000 duplicate key error")
    refused.code = 11000
    unknown = _core.WriteOutcomeUnknownError("insert_one: the write was sent and the connection failed")
    unknown.__cause__ = _core.NetworkError("the connection broke")
    concern = _core.WriteConcernError("waiting for replication timed out")
    concern.code = 64
    cases: list[tuple[BaseException | None, dict[str, str] | None]] = [
        (None, {"outcome": "applied"}),
        (refused, {"outcome": "refused", "error": "duplicate_key", "code": "11000"}),
        (unknown, {"outcome": "unknown", "error": "network"}),
        (concern, {"outcome": "applied", "error": "write_concern", "code": "64"}),
        (_core.ServerSelectionError("no primary"), None),  # not sent
    ]
    with bsonic.collect() if observed else contextlib.nullcontext():
        for error, expected in cases:
            await cancelled_once_handed_over(client, "insert_one", users, error=error)
            if expected is None:
                assert events == []
                continue
            (event,) = events
            events.clear()
            assert event.level == "warning"
            assert event.fields == {"operation": "insert_one", "database": "app", "collection": "users", **expected}
            assert event.message == (
                f"insert_one was cancelled after it was sent, and finished on its own ({expected['outcome']})"
            )


@pytest.mark.parametrize("observed", [False, True])
async def test_an_insert_many_cancelled_once_its_answer_was_handed_over_counts_its_documents(
    client: bsonic.Client, observed: bool
) -> None:
    events: list[bsonic.Event] = []
    client.on("operation.cancelled", events.append)
    users = client["app"]["users"]
    refused = _core.BulkWriteError("insert_many: 1 document was refused")
    refused.write_errors = (_core.DuplicateKeyError("E11000 duplicate key error"),)
    refused.inserted = (0, 1)  # in order: the documents after the refused one were not sent
    concern = _core.BulkWriteError("waiting for replication timed out")
    concern.write_concern_error = _core.WriteConcernError("waiting for replication timed out")
    concern.inserted = (0, 1, 2, 3, 4)
    unknown = _core.WriteOutcomeUnknownError("insert_many: the write was sent and the connection failed")
    unknown.__cause__ = _core.NetworkError("the connection broke")
    cases: list[tuple[BaseException | None, dict[str, str]]] = [
        (None, {"outcome": "applied", "applied": "5", "refused": "0", "unknown": "0", "unsent": "0"}),
        (refused, {"outcome": "refused", "error": "bulk_write", "applied": "2", "refused": "1", "unsent": "2"}),
        (concern, {"outcome": "applied", "error": "bulk_write", "applied": "5", "refused": "0", "unsent": "0"}),
        (unknown, {"outcome": "unknown", "error": "network", "applied": "0", "unknown": "5", "unsent": "0"}),
    ]
    with bsonic.collect() if observed else contextlib.nullcontext():
        for error, expected in cases:
            await cancelled_once_handed_over(client, "insert_many", users, ["an id"] * 5, error, writes=5)
            (event,) = events
            events.clear()
            assert event.fields == {
                "operation": "insert_many",
                "database": "app",
                "collection": "users",
                "applied": "0",
                "refused": "0",
                "unknown": "0",
                "unsent": "0",
                **expected,
            }


def test_a_bulk_write_answer_handed_over_to_a_cancelled_task_says_what_each_write_did() -> None:
    def handed(answer: Any) -> dict[str, str] | None:
        future: asyncio.Future[Any] = asyncio.Future(loop=asyncio.new_event_loop())
        future.set_result(answer)
        event = telemetry.handed_over("bulk_write", "app", None, future)
        future.get_loop().close()
        return None if event is None else event[1]

    duplicate = _core.DuplicateKeyError("E11000 duplicate key error")
    duplicate.code = 11000
    concern = _core.WriteConcernError("waiting for replication timed out")
    concern.code = 64
    network = _core.NetworkError("the connection broke")
    inserted, updated, deleted, failed, not_sent, unknown = range(6)
    outcomes = [(inserted, None), (updated, (1, 1, None)), (deleted, 1)]
    counts = {"applied": "3", "refused": "0", "unknown": "0", "unsent": "0"}
    assert handed((outcomes, None, None)) == {
        "operation": "bulk_write",
        "outcome": "applied",
        "database": "app",
        **counts,
    }
    assert handed((outcomes, concern, None)) == {
        "operation": "bulk_write",
        "outcome": "applied",
        "database": "app",
        "error": "write_concern",
        "code": "64",
        **counts,
    }
    refused = [*outcomes, (failed, duplicate), (not_sent, None)]
    assert handed((refused, None, None)) == {
        "operation": "bulk_write",
        "outcome": "refused",
        "database": "app",
        "error": "duplicate_key",
        "code": "11000",
        **counts,
        "refused": "1",
        "unsent": "1",
    }
    lost = [*refused, (unknown, None)]
    assert handed((lost, None, network)) == {
        "operation": "bulk_write",
        "outcome": "unknown",
        "database": "app",
        "error": "network",
        **counts,
        "refused": "1",
        "unknown": "1",
        "unsent": "1",
    }


async def test_a_read_or_a_call_cancelled_before_its_answer_reports_nothing_of_its_own(client: bsonic.Client) -> None:
    events: list[bsonic.Event] = []
    client.on("operation.cancelled", events.append)
    users = client["app"]["users"]
    await cancelled_once_handed_over(client, "find_one", users, {"_id": 1})
    native: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
    task = asyncio.ensure_future(client._call("insert_one", users, lambda stats: native))
    await asyncio.sleep(0)
    task.cancel()  # the native call's own future is cancelled: the core reports what it did
    with pytest.raises(asyncio.CancelledError):
        await task
    assert native.cancelled()
    assert events == []
