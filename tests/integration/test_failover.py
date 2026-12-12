"""Failover: the primary steps down, or is killed, while writes, transactions, change streams and cursors run.

Each test starts a replica set of its own (``scripts/mongodb.py``'s ``deployment()``, with an
election timeout of one second), so that stepping its primary down disturbs no other test. They run
where the integration tests run on a replica set (``BSONIC_TEST_TOPOLOGY=replset``, which CI's replica
set jobs set), on the release that deployment runs, and are skipped elsewhere.

The promises they check (docs/guides/errors-and-retries.md, ADR 0021):

* A retryable write is sent again at most once, and a write either succeeds, or raises
  ``WriteOutcomeUnknownError`` when it was sent and no answer came, or raises another error and was
  not applied.
* A transaction commits once or raises; what it wrote is all there or none of it is.
* A change stream resumes after a failover and hands over every change once.
* A cursor read across a failover ends: with its documents, or with a ``BsonicError``.
* Nothing waits past the client's ``timeout``.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from typing import Any

import pytest

import bsonic
from bsonic import Attr, field

pytestmark = [
    pytest.mark.server("a replica set of its own, whose primary the test steps down"),
    pytest.mark.skipif(
        os.environ.get("BSONIC_TEST_TOPOLOGY") != "replset",
        reason="failover tests run where the integration tests run on a replica set (BSONIC_TEST_TOPOLOGY=replset)",
    ),
    pytest.mark.timeout(300),
]

#: The client's timeout: each operation waits at most this long (retries included).
TIMEOUT = 15.0
#: How long a test waits for anything beyond an operation (an election, a change).
PATIENCE = TIMEOUT + 15.0


class Account(bsonic.Model, collection="failover_accounts"):
    owner: Attr[str]
    balance: Attr[int] = field(default=0)


class Transfer(bsonic.Model, collection="failover_transfers"):
    source: Attr[bsonic.ObjectId]
    target: Attr[bsonic.ObjectId]
    amount: Attr[int]


class Event(bsonic.Model, collection="failover_events"):
    n: Attr[int]


# ---- the deployment -----------------------------------------------------------------------------


class ReplicaSet:
    """A replica set of three members started for one test."""

    def __init__(self, deployment: Any) -> None:
        self.deployment = deployment
        self.uri: str = deployment.uri

    def _command(self, port: int, command: dict[str, Any], timeout: float = 30.0) -> dict[str, Any]:
        import mongodb

        with mongodb.Connection(port, timeout=timeout) as connection:
            return connection.command("admin", command)

    def _alive(self) -> list[Any]:
        return [server for server in self.deployment.servers if server.process.poll() is None]

    def primary(self, *, other_than: Any = None) -> Any:
        """The member that is primary now (waits for an election, and for one other than ``other_than``)."""
        deadline = time.monotonic() + PATIENCE
        while time.monotonic() < deadline:
            for server in self._alive():
                if server is other_than:
                    continue
                with contextlib.suppress(Exception):
                    if self._command(server.port, {"hello": 1}, timeout=2).get("isWritablePrimary"):
                        return server
            time.sleep(0.1)
        raise AssertionError("the replica set elected no primary in time")

    def fast_elections(self) -> None:
        """Elections after one second without a primary (rather than ten), and every member electable."""
        primary = self.primary()
        current = self._command(primary.port, {"replSetGetConfig": 1})["config"]
        # A new document rather than the one read: scripts/mongodb.py's codec reads ObjectIds
        # (settings.replicaSetId) as text, which a reconfig refuses.
        config = {
            "_id": current["_id"],
            "version": current["version"] + 1,
            "members": [
                {"_id": member["_id"], "host": member["host"], "priority": 1}  # no member takes the primary back
                for member in current["members"]
            ],
            "settings": {"electionTimeoutMillis": 1000, "heartbeatIntervalMillis": 250},
        }
        self._command(primary.port, {"replSetReconfig": config})

    def step_down(self) -> Any:
        """Steps the primary down for 10 seconds; returns the member that was primary."""
        primary = self.primary()
        with contextlib.suppress(Exception):  # the reply may be lost as the member closes connections
            self._command(primary.port, {"replSetStepDown": 10, "secondaryCatchUpPeriodSecs": 5, "force": True})
        self.primary(other_than=primary)  # another member was elected
        return primary

    def kill_primary(self) -> Any:
        """Kills the primary's process (SIGKILL); returns it. The two others elect a new one."""
        primary = self.primary()
        primary.process.kill()
        primary.process.wait()
        return primary


@pytest.fixture
def replica_set() -> Iterator[ReplicaSet]:
    import mongodb  # scripts/mongodb.py, on the pytest pythonpath

    version = os.environ.get("BSONIC_TEST_SERVER_VERSION", "")
    series = ".".join(version.split(".")[:2]) or None
    with mongodb.deployment("replset", series) as deployment:
        replica_set = ReplicaSet(deployment)
        replica_set.fast_elections()
        yield replica_set


@pytest.fixture
async def failover_client(replica_set: ReplicaSet) -> AsyncIterator[bsonic.Client]:
    async with bsonic.Client(
        replica_set.uri, default_database="failover", timeout=TIMEOUT, server_selection_timeout=TIMEOUT
    ) as client:
        await client.ensure_indexes(Account, Transfer, Event)
        yield client


async def bounded[T](call: Awaitable[T], what: str) -> T:
    """``call``, which must end within the client's timeout (and a margin for a loaded machine)."""
    try:
        return await asyncio.wait_for(call, TIMEOUT + 10)
    except TimeoutError:
        raise AssertionError(f"{what} did not end within the client's timeout of {TIMEOUT} s") from None


async def during[T](failover: Callable[[], Any], work: Callable[[], Awaitable[T]], *, delay: float = 0.3) -> T:
    """Runs ``work`` while ``failover`` happens in a thread, ``delay`` seconds after it started."""

    async def fail_over() -> None:
        await asyncio.sleep(delay)
        await asyncio.to_thread(failover)

    result, _ = await asyncio.gather(work(), fail_over())
    return result


# ---- writes -------------------------------------------------------------------------------------


@pytest.mark.parametrize("how", ["step_down", "kill_primary"])
async def test_each_write_succeeds_once_or_says_its_outcome(
    replica_set: ReplicaSet, failover_client: bsonic.Client, how: str
) -> None:
    client = failover_client
    repository = client.model(Account)
    outcomes: dict[bsonic.ObjectId, str] = {}

    async def write(index: int) -> None:
        account = Account(owner=f"o{index}", balance=index)
        try:
            await bounded(repository.create(account), "a create")
            outcomes[account.id] = "written"
        except bsonic.WriteOutcomeUnknownError:
            outcomes[account.id] = "unknown"
        except bsonic.BsonicError as error:
            outcomes[account.id] = f"refused: {type(error).__name__}"

    async def writes() -> list[bsonic.OperationRecord]:
        with bsonic.collect() as usage:
            for start in range(0, 400, 20):  # 20 at a time, for a few seconds around the failover
                await asyncio.gather(*(write(index) for index in range(start, start + 20)))
                await asyncio.sleep(0.02)
        return list(usage.records)

    records = await during(getattr(replica_set, how), writes)
    assert len(outcomes) == 400
    # Retryable writes are sent again once, at most.
    inserts = [record for record in records if record.operation == "insert_one"]
    assert inserts
    assert max(record.retries for record in inserts) <= 1, [record.retries for record in inserts]
    # What succeeded is there once; what was refused (with a known outcome) is not.
    await asyncio.to_thread(replica_set.primary)
    stored = {account.id for account in await bounded(Account.find(client).all(), "a read")}
    for id, outcome in outcomes.items():
        if outcome == "written":
            assert id in stored, f"{id} was written, and is not stored"
        elif outcome.startswith("refused"):
            assert id not in stored, f"{id} was {outcome}, and is stored"
    assert sum(outcome == "written" for outcome in outcomes.values()) > 0


async def test_model_updates_and_saves_keep_their_outcomes(
    replica_set: ReplicaSet, failover_client: bsonic.Client
) -> None:
    client = failover_client
    repository = client.model(Account)
    accounts = [await repository.create(Account(owner=f"o{index}")) for index in range(10)]
    increments: dict[bsonic.ObjectId, list[str]] = {account.id: [] for account in accounts}

    async def bump(account: Account) -> None:
        try:
            await bounded(repository.update(account.id, Account.balance.increment(1)), "an update")
            increments[account.id].append("written")
        except bsonic.WriteOutcomeUnknownError:
            increments[account.id].append("unknown")
        except bsonic.BsonicError:
            increments[account.id].append("refused")

    async def updates() -> None:
        for _ in range(30):
            await asyncio.gather(*(bump(account) for account in accounts))
            await asyncio.sleep(0.02)

    await during(replica_set.step_down, updates)
    await asyncio.to_thread(replica_set.primary)
    for account in accounts:
        stored = await bounded(repository.get_or_raise(account.id), "a read")
        written = increments[account.id].count("written")
        unknown = increments[account.id].count("unknown")
        # An update retried after a failover is applied once: never twice, never lost.
        assert written <= stored.balance <= written + unknown, (stored.balance, increments[account.id])


# ---- transactions -------------------------------------------------------------------------------


@pytest.mark.parametrize("how", ["step_down", "kill_primary"])
async def test_transactions_commit_once_or_raise(
    replica_set: ReplicaSet, failover_client: bsonic.Client, how: str
) -> None:
    client = failover_client
    repository = client.model(Account)
    source = await repository.create(Account(owner="source", balance=10_000))
    target = await repository.create(Account(owner="target", balance=0))
    committed = 0
    unknown = 0

    async def transfer() -> None:
        nonlocal committed, unknown
        try:
            async with client.transaction() as tx:
                tx.update(source, Account.balance.decrement(1))
                tx.update(target, Account.balance.increment(1))
                tx.create(Transfer(source=source.id, target=target.id, amount=1))
            committed += 1
        except bsonic.WriteOutcomeUnknownError:
            unknown += 1
        except bsonic.BsonicError:
            pass

    async def transfers() -> None:
        for _ in range(40):
            await bounded(asyncio.gather(*(transfer() for _ in range(4))), "transactions")
            await asyncio.sleep(0.02)

    await during(getattr(replica_set, how), transfers)
    await asyncio.to_thread(replica_set.primary)
    source_now = await bounded(repository.get_or_raise(source.id), "a read")
    target_now = await bounded(repository.get_or_raise(target.id), "a read")
    transfers_stored = await bounded(Transfer.find(client).count(), "a count")
    # All of a transaction or none of it: the balances and the transfers agree.
    assert source_now.balance + target_now.balance == 10_000
    assert target_now.balance == transfers_stored
    assert committed <= transfers_stored <= committed + unknown
    assert committed > 0


# ---- change streams -----------------------------------------------------------------------------


async def test_a_change_stream_resumes_and_hands_over_each_change_once(
    replica_set: ReplicaSet, failover_client: bsonic.Client
) -> None:
    client = failover_client
    repository = client.model(Event)
    written: list[int] = []
    seen: list[int] = []

    async with repository.watch(max_await_time=0.2) as stream:

        async def read() -> None:
            async for change in stream:
                assert change.new is not None
                seen.append(change.new.n)

        async def write() -> None:
            for n in range(200):
                with contextlib.suppress(bsonic.BsonicError):
                    await bounded(repository.create(Event(n=n)), "a create")
                await asyncio.sleep(0.01)
            # Writes of unknown outcome may have been written: what is stored is what the stream reports.
            stored = sorted(event.n for event in await bounded(Event.find(client).all(), "a read"))
            written.extend(stored)

        reader = asyncio.ensure_future(read())
        try:
            await during(replica_set.step_down, write, delay=0.5)
            deadline = time.monotonic() + PATIENCE
            while len(seen) < len(written) and not reader.done() and time.monotonic() < deadline:  # noqa: ASYNC110 - polls two conditions
                await asyncio.sleep(0.1)
            if reader.done():
                reader.result()  # the stream's error, if it ended with one
            assert len(seen) >= len(written), f"the stream stalled: {len(seen)} of {len(written)} changes"
        finally:
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await reader
    # Every change once, in the order of the writes (one writer: the oplog's order).
    assert seen == written


# ---- cursors ------------------------------------------------------------------------------------


@pytest.mark.parametrize("how", ["step_down", "kill_primary"])
async def test_a_cursor_read_across_a_failover_ends(
    replica_set: ReplicaSet, failover_client: bsonic.Client, how: str
) -> None:
    client = failover_client
    await client.model(Event).batch_create([Event(n=n) for n in range(500)])

    async def read() -> str:
        read: list[int] = []
        try:
            async for event in Event.find(client).sort(Event.n.asc()).batch_size(10):
                read.append(event.n)
                await asyncio.sleep(0.005)
        except bsonic.BsonicError as error:
            failure = error
        else:
            assert read == list(range(500))  # a cursor that ends without an error read every document
            return "read"
        if isinstance(failure, bsonic.ServerSelectionError):
            # The cursor's server is gone (killed, and found down by monitoring before the getMore
            # was sent): the members that answer, the primary among them, cannot serve its next
            # batch, and the message says so rather than that the read needs a primary.
            assert "needs a primary" not in str(failure), str(failure)
            assert "only from the server that opened it" in str(failure), str(failure)
        return f"raised {type(failure).__name__}"

    outcome = await during(getattr(replica_set, how), lambda: bounded(read(), "a cursor"), delay=0.5)
    assert outcome == "read" or outcome.startswith("raised")
    # The client works on after it, on the new primary.
    assert await bounded(Event.find(client).count(), "a count") == 500
