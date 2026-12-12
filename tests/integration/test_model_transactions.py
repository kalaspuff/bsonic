"""Transactions of models: ``client.transaction()`` blocks, and sessions where clients go (section 7)."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Annotated, Any

import pytest
from pydantic import Field

import bsonic
from bsonic import Attr, field
from tests.integration.conftest import FailPoints, cancel_once_held

TRANSIENT = "TransientTransactionError"
WRITE_CONCERN_FAILED = {"code": 64, "codeName": "WriteConcernFailed", "errmsg": "waiting for replication timed out"}


class Account(bsonic.Model, collection="accounts"):
    owner: Attr[str]
    balance: Attr[int] = field(default=0, ge=0)
    status: Attr[str] = field(default="active")
    updated_at: Attr[datetime] = bsonic.updated_at()
    version: Attr[str] = bsonic.version()

    __slots__ = ("events",)

    def _event(self, name: str) -> None:
        self.events = [*getattr(self, "events", []), name]

    @bsonic.before_save
    def before_save(self) -> None:
        self._event("before_save")

    @bsonic.after_save
    async def after_save(self) -> None:
        await asyncio.sleep(0)
        self._event("after_save")

    @bsonic.before_update
    def before_update(self) -> None:
        self._event("before_update")

    @bsonic.after_update
    def after_update(self) -> None:
        self._event("after_update")

    @bsonic.before_delete
    def before_delete(self) -> None:
        self._event("before_delete")

    @bsonic.after_delete
    def after_delete(self) -> None:
        self._event("after_delete")


class Transfer(bsonic.Model, collection="transfers"):
    reference: Attr[str] = field(unique=True)
    amount: Attr[int] = field(default=0)


class Log(bsonic.Model, collection="logs"):
    text: Attr[str] = field(default="")


class Wallet(bsonic.PydanticModel, collection="wallets"):
    owner: str
    balance: int = Field(default=0, ge=0)
    version: Annotated[str | None, bsonic.Version()] = None


class Slot(bsonic.Document):
    day: Attr[int]
    hour: Attr[int]


class Booking(bsonic.Model, collection="bookings"):
    id: Attr[Slot] = bsonic.id_field()  # a document: an id that does not hash
    seats: Attr[int] = field(default=0)


class Blob(bsonic.Model, collection="tx_blobs"):
    content: Attr[bytes] = field(default=b"")


MODELS = (Account, Transfer, Log, Wallet, Booking, Blob)


@pytest.fixture
def replicated(topology: str) -> None:
    if topology == "standalone":
        pytest.skip("transactions need a replica set or a sharded cluster")


@pytest.fixture
async def ready(models: bsonic.Client, replicated: None) -> bsonic.Client:
    """The models' client, with their collections and indexes created (before any transaction)."""
    for model in MODELS:
        collection = models.model(model).collection
        await collection.database.command({"create": collection.name})
    await models.ensure_indexes(*MODELS)
    return models


async def stored(client: bsonic.Client, model: type[Any], id: Any) -> dict[str, Any] | None:
    return await client.model(model).collection.find_one({"_id": {"$eq": id}})


async def test_a_transaction_applies_its_writes_together(ready: bsonic.Client) -> None:
    accounts = ready.model(Account)
    source = await accounts.create(Account(owner="source", balance=100))
    target = await accounts.create(Account(owner="target"))
    fees = await accounts.create(Account(owner="fees"))
    other = await accounts.create(Account(owner="other", balance=5))
    closing = await accounts.create(Account(owner="closing"))
    source.events = target.events = fees.events = other.events = closing.events = []
    other.owner = "renamed"
    created = Account(owner="new", balance=1)
    put = Account(owner="put", balance=2)
    before = fees.version

    async with ready.transaction() as tx:
        tx.update(source, Account.balance.decrement(30), condition=Account.balance >= 30)
        tx.update(target.id, Account.balance.increment(30), model=Account)
        tx.check(fees, Account.status == "active")
        tx.save(other)
        tx.create(created)
        tx.put(put)
        tx.delete(closing)
        tx.create(Transfer(reference="t1", amount=30))
        # Nothing is sent, or prepared, until the block ends.
        assert source.events == []
        assert await stored(ready, Account, created.id) is None
        assert len(tx) == 8

    # Each instance holds what its write left, and ran its hooks once.
    assert (source.balance, source.events) == (70, ["before_update", "after_update"])
    assert source.version == (await accounts.get_or_raise(source.id)).version
    assert target.balance == 0  # written by id: the instance is left alone
    assert fees.events == []  # a check runs no hooks
    assert fees.version != before
    assert fees.version == (await accounts.get_or_raise(fees.id)).version
    assert other.events == ["before_save", "after_save"]
    assert created.is_loaded
    assert created.events == ["before_save", "after_save"]
    assert put.is_loaded
    assert closing.events == ["before_delete", "after_delete"]
    assert not closing.is_loaded
    stored_balances = {account.owner: account.balance for account in await accounts.find().all()}
    assert stored_balances == {"source": 70, "target": 30, "fees": 0, "renamed": 5, "new": 1, "put": 2}
    assert [transfer.amount for transfer in await ready.model(Transfer).find().all()] == [30]
    # Instances bound by the transaction write themselves through the client's repositories.
    fees.status = "closed"
    await fees.save()
    await source.update(Account.balance.increment(1))
    assert source.balance == 71


async def test_pydantic_models_are_written_in_transactions(ready: bsonic.Client) -> None:
    wallets = ready.model(Wallet)
    source = await wallets.create(Wallet(owner="source", balance=10))
    target = await wallets.create(Wallet(owner="target"))
    balance = bsonic.attr(Wallet.balance)
    async with ready.transaction() as tx:
        tx.update(source, balance.decrement(4), condition=balance >= 4)
        tx.update(target, balance.increment(4))
        tx.create(Wallet(owner="third", balance=1))
    assert (source.balance, target.balance) == (6, 4)
    tx = ready.transaction().update(source, balance.decrement(100), condition=balance >= 100)
    with pytest.raises(bsonic.TransactionCanceledError) as caught:
        await tx.update(target, balance.increment(100)).commit()
    assert [reason.code for reason in caught.value.cancellation_reasons] == ["ConditionalCheckFailed", "None"]
    assert isinstance(caught.value.errors[0].document, Wallet)  # pyrefly: ignore[missing-attribute]
    assert (source.balance, target.balance) == (6, 4)
    assert sorted(wallet.balance for wallet in await wallets.find().all()) == [1, 4, 6]
    await ready.transaction().check(source, balance == 6).commit()
    assert source.version == (await wallets.get_or_raise(source.id)).version


async def test_a_failed_condition_cancels_the_transaction(ready: bsonic.Client) -> None:
    accounts = ready.model(Account)
    source = await accounts.create(Account(owner="source", balance=10))
    target = await accounts.create(Account(owner="target"))
    source.events = target.events = []
    version = source.version
    tx = ready.transaction()
    tx.update(target, Account.balance.increment(30))
    tx.update(source, Account.balance.decrement(30), condition=Account.balance >= 30)
    tx.create(Log(text="never"))
    with pytest.raises(bsonic.TransactionCanceledError, match="nothing was applied") as caught:
        await tx.commit()
    error = caught.value
    reasons = error.cancellation_reasons
    assert [(reason.index, reason.operation, reason.code) for reason in reasons] == [
        (0, "update Account", "None"),
        (1, "update Account", "ConditionalCheckFailed"),
        (2, "create Log", "None"),  # sent with the others, and undone with them
    ]
    assert [reason.failed for reason in reasons] == [False, True, False]
    assert reasons[1].target is source
    assert len(error.errors) == 1
    assert type(error.errors[0]) is bsonic.ConditionalCheckFailedError
    assert error.__cause__ is error.errors[0]
    assert not error.retryable
    assert error.operation == "transaction"
    assert error.code is None
    # Nothing was applied, and the instances are as they were (but for the hooks before the writes).
    assert {account.owner: account.balance for account in await accounts.find().all()} == {"source": 10, "target": 0}
    assert await ready.model(Log).find().count() == 0
    assert (source.balance, source.version, source.events) == (10, version, ["before_update"])
    assert target.events == ["before_update"]
    await source.update(Account.balance.decrement(5))  # the version read still holds


async def test_a_document_too_large_cancels_the_transaction_with_its_error(ready: bsonic.Client) -> None:
    blobs = ready.model(Blob)
    blob = await blobs.create(Blob(content=b"small"))
    large = b"x" * (16 * 1024 * 1024)
    tx = ready.transaction()
    tx.update(blob, Blob.content.set(large))
    with pytest.raises(bsonic.TransactionCanceledError) as caught:
        await tx.commit()
    (error,) = caught.value.errors
    assert isinstance(error, bsonic.DocumentTooLargeError)
    assert caught.value.__cause__ is error
    # bsonic refuses a document too large before it sends it, on a server as on the in-memory
    # MongoDB, alone or after other writes, and whether or not it is larger than a server takes
    # in a request (#601).
    for content in (large, b"x" * 17_000_000):
        for others in (0, 1):
            tx = ready.transaction()
            if others:
                tx.update(blob, Blob.content.set(b"changed"))
            tx.create(Blob(content=content))
            with pytest.raises(bsonic.TransactionCanceledError) as refused:
                await tx.commit()
            (error,) = refused.value.errors
            assert type(error) is bsonic.DocumentTooLargeError
            assert error.code is None
            assert "insert document must be within 16777216 bytes" in str(error)
            assert [reason.code for reason in refused.value.cancellation_reasons] == [
                *["None"] * others,
                "DocumentTooLargeError",
            ]
    assert (await blobs.get_or_raise(blob.id)).content == b"small"
    assert await blobs.find().count() == 1


async def test_versions_ids_and_unique_indexes_cancel_the_transaction(ready: bsonic.Client) -> None:
    accounts = ready.model(Account)
    account = await accounts.create(Account(owner="a", balance=10))
    stale = await accounts.get_or_raise(account.id)
    await account.update(Account.balance.increment(1))
    with pytest.raises(bsonic.TransactionCanceledError) as caught:
        await ready.transaction().check(stale).update(account, Account.balance.increment(1)).commit()
    assert [reason.code for reason in caught.value.cancellation_reasons] == ["ConditionalCheckFailed", "None"]
    conflict = caught.value.errors[0]
    assert isinstance(conflict, bsonic.VersionConflictError)
    assert conflict.expected_version == stale.version

    await ready.model(Transfer).create(Transfer(reference="taken"))
    tx = ready.transaction().update(account, Account.balance.increment(1)).create(Transfer(reference="taken"))
    tx.create(Log(text="after"))  # MongoDB stops at the write it refuses
    with pytest.raises(bsonic.TransactionCanceledError) as caught:
        await tx.commit()
    assert [reason.code for reason in caught.value.cancellation_reasons] == ["None", "DuplicateKey", "NotSent"]
    unique = caught.value.errors[0]
    assert isinstance(unique, bsonic.UniqueConstraintError)
    assert (unique.model, unique.field, unique.value) == (Transfer, "reference", "taken")
    assert (caught.value.code, caught.value.code_name) == (11000, "DuplicateKey")

    with pytest.raises(bsonic.TransactionCanceledError) as caught:
        await ready.transaction().create(Account(id=account.id, owner="again")).commit()
    assert isinstance(caught.value.errors[0], bsonic.DocumentAlreadyExistsError)

    with pytest.raises(bsonic.TransactionCanceledError) as caught:
        await ready.transaction().update(bsonic.ObjectId(), Account.balance.increment(1), model=Account).commit()
    assert isinstance(caught.value.errors[0], bsonic.DocumentNotFoundError)
    assert (await accounts.get_or_raise(account.id)).balance == 11


async def test_every_updated_instance_takes_its_document(ready: bsonic.Client) -> None:
    accounts = ready.model(Account)
    many = [await accounts.create(Account(owner=f"owner {number}")) for number in range(40)]
    bookings = ready.model(Booking)
    slots = [await bookings.create(Booking(id=Slot(day=1, hour=hour))) for hour in range(3)]
    async with ready.transaction() as tx:
        for number, account in enumerate(many):
            tx.update(account, Account.balance.increment(number))
        for hour, booking in enumerate(slots):
            tx.update(booking, Booking.seats.increment(hour + 1))
    assert [account.balance for account in many] == list(range(40))
    assert [booking.seats for booking in slots] == [1, 2, 3]
    stored = {account.id: account.version for account in await accounts.find().all()}
    assert all(account.version == stored[account.id] for account in many)


async def test_a_delete_of_a_document_gone_is_no_error(ready: bsonic.Client) -> None:
    accounts = ready.model(Account)
    account = await accounts.create(Account(owner="a"))
    gone = await accounts.create(Account(owner="gone"))
    await accounts.delete(gone.id)
    gone.events = []
    async with ready.transaction() as tx:
        tx.delete(gone.id, model=Account)
        tx.delete(gone)
        tx.update(account, Account.balance.increment(1))
    assert account.balance == 1
    assert gone.events == ["before_delete"]  # as delete() of a document gone: no after_delete
    assert gone.is_loaded


async def test_a_check_conflicts_with_a_writer_of_its_document(ready: bsonic.Client) -> None:
    accounts = ready.model(Account)
    account = await accounts.create(Account(owner="a"))
    log = ready.model(Log)
    retried = asyncio.Event()
    ready.on("transaction.retry", lambda event: retried.set())
    async with ready.start_session() as holder:
        # Another transaction closes the account, and commits after this one checked it.
        await holder.start_transaction()
        await holder.model(Account).update(account.id, Account.status.set("closed"))
        checking = ready.transaction()
        checking.check(account.id, Account.status == "active", model=Account)
        checking.create(Log(text="paid"))
        committing = asyncio.ensure_future(checking.commit())
        await asyncio.wait_for(retried.wait(), 10)
        await holder.commit_transaction()
        with pytest.raises(bsonic.TransactionCanceledError) as caught:
            await committing
    # Run again, it read the closed account: the check failed, and the log was not written.
    assert isinstance(caught.value.errors[0], bsonic.ConditionalCheckFailedError)
    assert await log.find().count() == 0


async def test_transient_errors_send_the_writes_again_without_running_hooks_again(
    ready: bsonic.Client, fail_points: FailPoints
) -> None:
    accounts = ready.model(Account)
    account = await accounts.create(Account(owner="a"))
    account.events = []
    failing = fail_points.fail(["commitTransaction"], errorCode=251, errorLabels=[TRANSIENT])  # NoSuchTransaction
    async with failing, ready.transaction() as tx:
        tx.update(account, Account.balance.increment(5))
        tx.create(Log(text="once"))
    assert account.events == ["before_update", "after_update"]
    assert account.balance == 5
    assert (await accounts.get_or_raise(account.id)).balance == 5
    assert await ready.model(Log).find().count() == 1


async def test_an_unknown_commit_outcome_is_settled_by_the_next_write(
    ready: bsonic.Client, fail_points: FailPoints
) -> None:
    accounts = ready.model(Account)
    account = await accounts.create(Account(owner="a"))
    account.events = []
    async with fail_points.fail(["commitTransaction"], times=1000, writeConcernError=WRITE_CONCERN_FAILED):
        with pytest.raises(bsonic.WriteOutcomeUnknownError, match="may have been applied"):
            await ready.transaction(timeout=0.3).update(account, Account.balance.increment(5)).commit()
    assert account.balance == 0  # left as it was, remembering the write
    assert account.events == ["before_update"]
    # Here the commit was applied: the next write reads the document, and goes on from there.
    await account.update(Account.balance.increment(1))
    assert account.balance == 6


async def test_a_transaction_cancelled_while_its_commit_runs_is_settled_once_the_commit_ended(
    ready: bsonic.Client, fail_points: FailPoints
) -> None:
    accounts = ready.model(Account)
    account = await accounts.create(Account(owner="a"))
    async with fail_points.fail(["commitTransaction"], blockConnection=True, blockTimeMS=500):
        # The commit goes on without its caller: the instance remembers a write whose call was
        # cancelled, and its next write waits for the core to end the commit before reading to settle it.
        await cancel_once_held(ready.transaction().update(account, Account.balance.increment(5)).commit(), fail_points)
        unresolved = account._bsonic_unresolved  # pyright: ignore[reportAttributeAccessIssue]
        assert (unresolved.kind, unresolved.cancelled) == ("update", True)
        await account.update(Account.balance.increment(1))
    assert account.balance == 6


async def raises_in_the_block(transaction: bsonic.Transaction, account: Account) -> None:
    async with transaction as tx:
        tx.update(account, Account.balance.increment(5))
        raise LookupError


async def test_registered_writes_are_sent_only_by_the_commit(ready: bsonic.Client) -> None:
    accounts = ready.model(Account)
    account = await accounts.create(Account(owner="a"))
    with pytest.raises(LookupError):
        await raises_in_the_block(ready.transaction(), account)
    assert (await accounts.get_or_raise(account.id)).balance == 0
    tx = ready.transaction()
    await tx.commit()  # no writes: nothing is sent
    with pytest.raises(RuntimeError, match="committed already"):
        await tx.commit()
    with pytest.raises(RuntimeError, match="committed already"):
        tx.update(account, Account.balance.increment(5))
    await ready.transaction().save(account).commit()  # nothing changed: nothing is sent


async def test_a_standalone_server_refuses_transactions_before_hooks_run(models: bsonic.Client, topology: str) -> None:
    if topology != "standalone":
        pytest.skip("a standalone server refuses transactions")
    account = await models.model(Account).create(Account(owner="a"))
    account.events = []
    with pytest.raises(bsonic.UnsupportedTopologyError):
        await models.transaction().update(account, Account.balance.increment(1)).commit()
    assert account.events == []


# ---- sessions where clients go -----------------------------------------------------------------


async def test_a_session_is_accepted_wherever_a_client_is(ready: bsonic.Client) -> None:
    accounts = ready.model(Account)
    source = await accounts.create(Account(owner="source", balance=100))
    target = await accounts.create(Account(owner="target"))

    async def transfer(session: bsonic.Session) -> Account:
        read = await Account.get(session, source.id)
        assert read is not None
        await read.update(Account.balance.decrement(30), condition=Account.balance >= 30)
        await session.model(Account).update(target.id, Account.balance.increment(30))
        created = await Account.create(session, owner="audit", balance=0)
        # Reads in the transaction see its writes; reads outside do not yet.
        assert [account.owner for account in await Account.find(session, Account.balance == 30).all()] == ["target"]
        assert (await accounts.get_or_raise(target.id)).balance == 0
        assert await accounts.get(created.id) is None
        assert read._bsonic_repo.session is session  # pyrefly: ignore[missing-attribute]
        return read

    read = await ready.run_transaction(transfer)
    assert read.balance == 70
    assert {account.owner: account.balance for account in await accounts.find().all()} == {
        "source": 70,
        "target": 30,
        "audit": 0,
    }
    # The session ended: the instance writes itself through the client's repository.
    await read.update(Account.balance.increment(1))
    assert (await accounts.get_or_raise(source.id)).balance == 71


async def test_an_exception_aborts_the_model_writes_of_the_function(ready: bsonic.Client) -> None:
    accounts = ready.model(Account)
    account = await accounts.create(Account(owner="a", balance=10))

    async def fails(session: bsonic.Session) -> None:
        await session.model(Account).update(account.id, Account.balance.increment(5))
        await Log.create(session, text="never")
        raise LookupError

    with pytest.raises(LookupError):
        await ready.run_transaction(fails)
    assert (await accounts.get_or_raise(account.id)).balance == 10
    assert await ready.model(Log).find().count() == 0


async def test_refused_writes_in_a_session_transaction_are_explained(ready: bsonic.Client) -> None:
    accounts = ready.model(Account)
    account = await accounts.create(Account(owner="a"))
    stale = await accounts.get_or_raise(account.id)
    await account.update(Account.balance.increment(1))
    await ready.model(Transfer).create(Transfer(reference="taken"))

    async def stale_write(session: bsonic.Session) -> None:
        await session.model(Account).save(stale)  # read in the transaction, which is still in progress

    stale.balance = 5
    with pytest.raises(bsonic.VersionConflictError):
        await ready.run_transaction(stale_write)

    async def duplicate(session: bsonic.Session) -> None:
        # MongoDB aborted the transaction: why is read outside it.
        await Transfer.create(session, reference="taken")

    with pytest.raises(bsonic.UniqueConstraintError) as caught:
        await ready.run_transaction(duplicate)
    assert caught.value.field == "reference"


async def test_session_repositories_refuse_batches_in_transactions_and_change_streams(ready: bsonic.Client) -> None:
    async with ready.start_session() as session:
        logs = session.model(Log)
        assert session.model(Log) is logs
        assert "in a session" in repr(logs)
        with pytest.raises(ValueError, match="in a session"):
            logs.watch()
        await logs.batch_create([Log(text="outside a transaction")])

        async def batch(session: bsonic.Session) -> None:
            await session.model(Log).batch_create([Log(text="in a transaction")])

        with pytest.raises(ValueError, match="in a transaction"):
            await session.run_transaction(batch)
    with pytest.raises(ValueError, match="ended"):
        session.model(Log)
    assert [log.text for log in await ready.model(Log).find().all()] == ["outside a transaction"]


async def test_writes_by_filter_go_in_the_transaction_with_the_other_writes(ready: bsonic.Client) -> None:
    accounts = ready.model(Account)
    logs = ready.model(Log)
    ada = await accounts.create(Account(owner="ada", balance=5))
    other = await accounts.create(Account(owner="other", balance=5))
    for text in ("ada", "ada", "other"):
        await logs.create(Log(text=text))
    ada.events = []

    async with ready.transaction() as tx:
        tx.delete(ada)
        tx.delete_many(Log.text == "ada")
        tx.update_many(Account.owner == "other", Account.balance.increment(10))
        tx.update_many(Account.owner == "nobody", Account.balance.increment(10))  # matches nothing: no error
        tx.delete_many(Log.text == "nobody")
        # Nothing is sent before the block ends.
        assert await logs.find(Log.text == "ada").count() == 2

    assert [log.text for log in await logs.find().all()] == ["other"]
    assert [(account.owner, account.balance) for account in await accounts.find().all()] == [("other", 15)]
    assert (await accounts.get_or_raise(other.id)).version != other.version  # bsonic stamps what it updates
    assert ada.events == ["before_delete", "after_delete"]  # the instance's hooks, none of the filter writes'


async def test_writes_by_filter_run_in_the_order_they_were_registered(ready: bsonic.Client) -> None:
    accounts = ready.model(Account)
    created = Account(owner="new", balance=1)
    async with ready.transaction() as tx:
        tx.create(created)
        tx.update_many(Account.owner == "new", Account.balance.increment(10))
        tx.update_many(Account.balance == 11, Account.status.set("seen"))
        tx.create(Log(text="x"))
        tx.delete_many(bsonic.raw_filter({}), model=Log)  # every document of Log, the one just created too
    stored_account = await accounts.get_or_raise(created.id)
    assert (stored_account.balance, stored_account.status) == (11, "seen")
    assert await ready.model(Log).find().count() == 0


async def test_an_upsert_by_filter_in_a_transaction_inserts_with_the_defaults(ready: bsonic.Client) -> None:
    accounts = ready.model(Account)
    for _ in range(2):
        async with ready.transaction() as tx:
            tx.update_many(Account.owner == "new", Account.balance.increment(5), upsert=True)
    (account,) = await accounts.find().all()
    assert (account.owner, account.balance, account.status) == ("new", 10, "active")
    assert len(account.version) == 16
    # The filter's equalities and the defaults are what an insert holds.
    (document,) = [item async for item in accounts.collection.find({})]
    assert set(document) == {"_id", "owner", "balance", "status", "updated_at", "version"}


async def test_a_refused_write_cancels_the_writes_by_filter_with_the_others(ready: bsonic.Client) -> None:
    accounts = ready.model(Account)
    await accounts.create(Account(owner="a", balance=1))
    logs = ready.model(Log)
    await logs.create(Log(text="x"))
    await ready.model(Transfer).create(Transfer(reference="t1"))
    tx = ready.transaction()
    tx.update_many(Account.owner == "a", Account.balance.increment(1))
    tx.delete_many(Log.text == "x")
    tx.create(Transfer(reference="t1"))  # a unique index refuses it
    with pytest.raises(bsonic.TransactionCanceledError, match="nothing was applied") as caught:
        await tx.commit()
    reasons = caught.value.cancellation_reasons
    assert [(reason.operation, reason.code) for reason in reasons] == [
        ("update_many Account", "None"),
        ("delete_many Log", "None"),
        ("create Transfer", "DuplicateKey"),
    ]
    assert reasons[0].target is None
    assert [account.balance for account in await accounts.find().all()] == [1]
    assert await logs.find().count() == 1


async def test_a_unique_index_that_refuses_a_write_by_filter_cancels_the_transaction(ready: bsonic.Client) -> None:
    transfers = ready.model(Transfer)
    await transfers.create(Transfer(reference="t1"))
    await transfers.create(Transfer(reference="t2"))
    tx = ready.transaction()
    tx.update_many(Transfer.reference == "t2", Transfer.reference.set("t1"))
    with pytest.raises(bsonic.TransactionCanceledError) as caught:
        await tx.commit()
    assert type(caught.value.errors[0]) is bsonic.UniqueConstraintError
    assert sorted(transfer.reference for transfer in await transfers.find().all()) == ["t1", "t2"]


async def test_writes_by_filter_in_a_transaction_that_retries_are_sent_again(
    ready: bsonic.Client, fail_points: FailPoints
) -> None:
    logs = ready.model(Log)
    await logs.create(Log(text="x"))
    await ready.model(Account).create(Account(owner="a"))
    failing = fail_points.fail(["commitTransaction"], errorCode=251, errorLabels=[TRANSIENT])  # NoSuchTransaction
    async with failing, ready.transaction() as tx:
        tx.delete_many(Log.text == "x")
        tx.update_many(Account.owner == "a", Account.balance.increment(2))
    assert await logs.find().count() == 0
    assert [account.balance for account in await ready.model(Account).find().all()] == [2]


async def test_instances_read_outside_write_in_the_session_passed_to_them(ready: bsonic.Client) -> None:
    # #321: `await account.save(session)` and the other instance writes run in the session's transaction.
    ada = await Account.create(ready, owner="ada", balance=10)
    bob = await Account.create(ready, owner="bob", balance=5)
    log = await Log.create(ready, text="kept")

    async def move(session: bsonic.Session) -> None:
        await ada.refresh(session)
        ada.balance -= 3
        await ada.save(session)
        await bob.update(session, Account.balance.increment(3))
        await log.delete(session)

    await ready.run_transaction(move)
    assert (await stored(ready, Account, ada.id) or {})["balance"] == 7
    assert (await stored(ready, Account, bob.id) or {})["balance"] == 8
    assert await stored(ready, Log, log.id) is None

    async def aborted(session: bsonic.Session) -> None:
        bob.balance = 0
        await bob.put(session)
        raise RuntimeError("abort")

    with pytest.raises(RuntimeError, match="abort"):
        await ready.run_transaction(aborted)
    assert (await stored(ready, Account, bob.id) or {})["balance"] == 8


async def test_hooks_of_the_client_run_after_the_commit_outside_the_transaction(ready: bsonic.Client) -> None:
    # What the guides' audit recipe relies on (#602): a hook of a client.transaction() write has no
    # session, and runs once the transaction committed; an entry registered in the block commits with it.
    seen: list[tuple[str, bsonic.Session | None, int]] = []

    async def audit(transfer: Transfer, context: bsonic.HookContext) -> None:
        committed = await context.client.model(Transfer).find(Transfer.id == transfer.id).count()
        seen.append((context.operation, context.session, committed))
        await (context.session or context.client).model(Log).create(Log(text=f"{context.operation} transfer"))

    remove = ready.hook("after_save", Transfer, audit, name="audit")
    try:
        first, second = Transfer(reference="t1", amount=1), Transfer(reference="t2", amount=2)
        async with ready.transaction() as tx:
            tx.create(first)
            with tx.without_hooks("audit"):
                tx.create(second)
            tx.create(Log(text="create transfer"))
        assert seen == [("create", None, 1)]  # after the commit, without a session
        assert await ready.model(Log).find().count() == 2

        async def create(session: bsonic.Session) -> None:
            await session.model(Transfer).create(Transfer(reference="t3", amount=3))

        async with ready.start_session() as session:
            await session.run_transaction(create)
        assert seen[1][1] is session  # in the session's transaction
        assert await ready.model(Log).find().count() == 3
    finally:
        remove()
