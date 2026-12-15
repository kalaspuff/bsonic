"""Batches on a real server: batch_create, batch_put, batch_delete and the batch writer.

Each batch is one ``bulk_write`` call: one ``bulkWrite`` command on MongoDB 8.0 and later, and
before 8.0 an ``insert`` per collection and a request for every other write (inserts alone, an
``insert`` per collection on every version). Either way each write gets its own outcome, which
these tests check on every version and topology.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

import pytest

import bsonic
from bsonic import Attr, ObjectId, field
from bsonic._core import encode
from tests.integration.conftest import (
    FailPoints,
    cancel_once_answered,
    cancel_once_handed_over,
    cancel_once_held,
    cancelled_event,
)


class Member(bsonic.Model, collection="members"):
    email: Attr[str] = field(unique=True)
    name: Attr[str] = field(default="")
    visits: Attr[int] = field(default=0, ge=0, le=10)
    created_at: Attr[datetime] = bsonic.created_at()
    updated_at: Attr[datetime] = bsonic.updated_at()
    version: Attr[str] = bsonic.version()

    __slots__ = ("events",)

    def _log(self, event: str) -> None:
        self.events = [*getattr(self, "events", []), event]

    @bsonic.before_save
    def saving(self) -> None:
        self._log("before_save")

    @bsonic.after_save
    async def saved(self) -> None:
        await asyncio.sleep(0)
        self._log("after_save")

    @bsonic.before_update
    def updating(self) -> None:
        self._log("before_update")

    @bsonic.after_update
    def updated(self) -> None:
        self._log("after_update")

    @bsonic.before_delete
    def deleting(self) -> None:
        self._log("before_delete")

    @bsonic.after_delete
    def deleted(self) -> None:
        self._log("after_delete")


class Account(bsonic.Model, collection="accounts"):
    """An unversioned model."""

    owner: Attr[str]
    balance: Attr[int] = field(default=0, ge=0)


class Ticket(bsonic.Model, collection="tickets"):
    """A model whose ``before_save`` hook refuses a title."""

    title: Attr[str]

    @bsonic.before_save
    def check(self) -> None:
        if self.title == "refused":
            raise ValueError("a refused title")


class Gated(bsonic.Model, collection="gated"):
    """A model whose async ``after_save`` hook waits, once a test gives it a gate, until it is cancelled."""

    title: Attr[str]

    __slots__ = ("entered",)

    def gate(self) -> asyncio.Event:
        """Makes its ``after_save`` wait: the event is set as it starts to."""
        self.entered = asyncio.Event()
        return self.entered

    @bsonic.after_save
    async def saved(self) -> None:
        entered = getattr(self, "entered", None)
        if entered is not None:
            entered.set()
            await asyncio.Event().wait()


class Cart(bsonic.Model, collection="carts"):
    items: Attr[list[str]] = field(default_factory=list)


def calls(client: bsonic.Client, operation: str) -> int:
    found = client.metrics().operations.get(operation)
    return found.calls if found is not None else 0


async def stored(client: bsonic.Client, model: type[bsonic.Model], id: Any) -> dict[str, Any] | None:
    return await client.model(model).collection.find_one({"_id": id})


@pytest.fixture
async def members(models: bsonic.Client) -> bsonic.Repository[Member]:
    await models.ensure_indexes(Member)
    return models.model(Member)


# ---- documents too large to store --------------------------------------------------------------------


class Attachment(bsonic.Model, collection="attachments"):
    content: Attr[bytes] = field(default=b"")
    views: Attr[int] = field(default=0)


#: Larger than the 16 MiB a document MongoDB stores.
TOO_LARGE = b"x" * (16 * 1024 * 1024)


#: Larger than the 16 MiB and 16 KiB of a write that a server takes in a request: sent in a
#: bulkWrite, it made the server refuse the whole request (#601).
HOSTILE = b"x" * 17_000_000


async def test_documents_too_large_to_store_are_refused_and_nothing_else_is_lost(models: bsonic.Client) -> None:
    attachments = models.model(Attachment)
    with pytest.raises(bsonic.DocumentTooLargeError, match="must be within 16777216 bytes"):
        await attachments.create(Attachment(content=TOO_LARGE))
    assert await attachments.collection.count_documents() == 0
    # A batch refuses it alone, as it does an instance that a unique index refuses (#601).
    large = Attachment(content=TOO_LARGE)
    with pytest.raises(bsonic.BatchWriteError) as created:
        await attachments.batch_create([Attachment(), large, Attachment()])
    assert created.value.result == bsonic.BatchWriteResult(created=2)
    assert [(write.target, type(write.error)) for write in created.value.failed] == [
        (large, bsonic.DocumentTooLargeError)
    ]
    await attachments.delete_many(Attachment.views == 0)
    read, other = await attachments.create(Attachment()), await attachments.create(Attachment())
    # bsonic refuses each too-large write before it sends the batch, on every version and backend:
    # the batch's other writes go (#601).
    for content in (TOO_LARGE, HOSTILE):
        big, replacement = Attachment(content=content), Attachment(content=content)
        batch = models.batch_writer()
        batch.update(read, Attachment.views.increment())
        batch.create(big)
        batch.put(replacement)
        batch.update(other, Attachment.content.set(content))
        with pytest.raises(bsonic.BatchWriteError) as caught:
            await batch.flush()
        assert caught.value.result == bsonic.BatchWriteResult(updated=1)
        assert not caught.value.unsent
        failed = caught.value.failed
        assert [write.target for write in failed] == [big, replacement, other]
        for write, what in zip(failed, ("insert", "replacement", "update"), strict=True):
            assert type(write.error) is bsonic.DocumentTooLargeError
            assert write.error.code is None  # bsonic's refusal: nothing was sent
            assert f"{what} document must be within 16777216 bytes" in str(write.error)
    assert sorted(attachment.views for attachment in await attachments.find().all()) == [0, 2]
    # No write is left unsettled.
    await read.update(Attachment.views.increment())
    await other.update(Attachment.views.increment())
    assert sorted(attachment.views for attachment in await attachments.find().all()) == [1, 3]


async def test_an_ordered_batch_stops_at_a_document_too_large(models: bsonic.Client) -> None:
    attachments = models.model(Attachment)
    read = await attachments.create(Attachment())
    big, after = Attachment(content=HOSTILE), Attachment()
    batch = models.batch_writer(ordered=True)
    batch.update(read, Attachment.views.increment())
    batch.create(big)
    batch.create(after)
    with pytest.raises(bsonic.BatchWriteError) as caught:
        await batch.flush()
    assert caught.value.result == bsonic.BatchWriteResult(updated=1)
    assert [(write.target, type(write.error)) for write in caught.value.failed] == [(big, bsonic.DocumentTooLargeError)]
    assert [unsent.target for unsent in caught.value.unsent] == [after]
    assert "the first (create() of an Attachment) with DocumentTooLargeError" in str(caught.value)
    assert await attachments.collection.count_documents() == 1
    assert (await attachments.get_or_raise(read.id)).views == 1
    # A batch that fails first reaches no document too large: it is not sent either.
    batch = models.batch_writer(ordered=True)
    batch.create(Attachment(id=read.id))
    batch.create(big)
    with pytest.raises(bsonic.BatchWriteError) as caught:
        await batch.flush()
    assert [type(write.error) for write in caught.value.failed] == [bsonic.DocumentAlreadyExistsError]
    assert [unsent.target for unsent in caught.value.unsent] == [big]


# ---- batch_create ----------------------------------------------------------------------------------


async def test_batch_create_creates_each_instance_in_one_call(
    models: bsonic.Client, members: bsonic.Repository[Member]
) -> None:
    batch = [Member(email=f"m{n}@example.com", name=f"M{n}") for n in range(3)]
    result = await members.batch_create(batch)
    assert result == bsonic.BatchWriteResult(created=3)
    assert result.written == 3
    assert calls(models, "bulk_write") == 1
    for member in batch:
        assert member.is_loaded
        assert member.events == ["before_save", "after_save"]
        assert member.created_at == member.updated_at
        assert len(member.version) == 16
        assert await members.get(member.id) == member
    assert await members.batch_create([]) == bsonic.BatchWriteResult()
    assert calls(models, "bulk_write") == 1  # nothing to send


async def test_batch_create_reports_each_refused_instance_and_creates_the_others(
    members: bsonic.Repository[Member],
) -> None:
    ada = await members.create(Member(email="ada@example.com"))
    same_id = Member(id=ada.id, email="other@example.com")
    same_email = Member(email="ada@example.com")
    fresh = Member(email="bob@example.com")
    with pytest.raises(bsonic.BatchWriteError) as caught:
        await members.batch_create([same_id, same_email, fresh])
    error = caught.value
    assert error.result == bsonic.BatchWriteResult(created=1)
    assert error.unsent == ()
    assert error.write_concern_error is None
    assert [(failed.kind, failed.target, failed.model) for failed in error.failed] == [
        ("create", same_id, Member),
        ("create", same_email, Member),
    ]
    taken = error.failed[0].error
    assert isinstance(taken, bsonic.DocumentAlreadyExistsError)
    assert taken.id == ada.id
    unique = error.failed[1].error
    assert isinstance(unique, bsonic.UniqueConstraintError)
    assert unique.fields == ("email",)
    assert unique.index == "email_1"
    assert unique.value == "ada@example.com"
    assert unique.code == 11000
    assert "ada@example.com" not in str(error)
    assert "2 of the batch's 3 writes failed" in str(error)
    assert fresh.is_loaded
    assert fresh.events == ["before_save", "after_save"]
    assert not same_id.is_loaded
    assert same_id.events == ["before_save"]
    assert not same_email.is_loaded
    assert (await members.get_or_raise(ada.id)).email == "ada@example.com"
    assert await members.get(fresh.id) is not None


async def test_an_ordered_batch_stops_at_the_first_failed_write(members: bsonic.Repository[Member]) -> None:
    ada = await members.create(Member(email="ada@example.com"))
    first, second, third = Member(email="a@example.com"), Member(id=ada.id, email="b@example.com"), Member(email="c")
    with pytest.raises(bsonic.BatchWriteError) as caught:
        await members.batch_create([first, second, third], ordered=True)
    error = caught.value
    assert error.result == bsonic.BatchWriteResult(created=1)
    assert [failed.target for failed in error.failed] == [second]
    assert [(unsent.kind, unsent.target, unsent.model) for unsent in error.unsent] == [("create", third, Member)]
    assert "1 was not sent" in str(error)
    assert first.is_loaded
    assert not third.is_loaded
    assert await members.get(third.id) is None


# ---- batch_put and batch_delete --------------------------------------------------------------------


async def test_batch_put_creates_and_replaces(members: bsonic.Repository[Member]) -> None:
    old = await members.create(Member(email="old@example.com", name="Old"))
    old.name = "Renamed"
    new = Member(email="new@example.com")
    result = await members.batch_put([old, new])
    assert result == bsonic.BatchWriteResult(created=1, replaced=1)
    read = await members.get_or_raise(old.id)
    assert read.name == "Renamed"
    assert read.created_at == old.created_at  # kept
    assert read.version == old.version
    assert new.is_loaded
    assert old.events == ["before_save", "after_save", "before_save", "after_save"]


async def test_batch_delete_deletes_by_instance_and_by_id(
    models: bsonic.Client, members: bsonic.Repository[Member]
) -> None:
    one, two, three = [await members.create(Member(email=f"{n}@example.com")) for n in range(3)]
    result = await members.batch_delete([one, two.id, ObjectId()])  # a missing id is no error
    assert result == bsonic.BatchWriteResult(deleted=2)
    assert not one.is_loaded
    assert one.events == ["before_save", "after_save", "before_delete", "after_delete"]
    assert await members.get(one.id) is None
    assert await members.get(two.id) is None
    # A versioned instance that another writer changed is not deleted.
    await members.collection.update_one({"_id": three.id}, {"$set": {"version": "another"}})
    with pytest.raises(bsonic.BatchWriteError) as caught:
        await members.batch_delete([three])
    error = caught.value
    assert isinstance(error.failed[0].error, bsonic.VersionConflictError)
    assert error.result == bsonic.BatchWriteResult()
    assert three.is_loaded
    assert await stored(models, Member, three.id) is not None
    # An instance whose document is gone is no error either.
    await members.collection.delete_one({"_id": three.id})
    assert await members.batch_delete([three]) == bsonic.BatchWriteResult()


# ---- the batch writer ------------------------------------------------------------------------------


async def test_a_batch_writer_writes_several_models_in_one_call(
    models: bsonic.Client, members: bsonic.Repository[Member]
) -> None:
    account = await models.model(Account).create(Account(owner="ada", balance=10))
    cart = await models.model(Cart).create(Cart(items=["book"]))
    changed = await members.create(Member(email="changed@example.com"))
    unchanged = await members.create(Member(email="unchanged@example.com"))
    changed.name = "Changed"
    new = Member(email="new@example.com")
    async with models.batch_writer() as batch:
        batch.create(order := Cart(items=["pen"]))
        batch.update(account, Account.balance.decrement(4))
        batch.delete(cart)
        batch.save(changed)
        batch.save(unchanged)  # nothing to send
        batch.save(new)  # created
        assert len(batch) == 6
        assert repr(batch) == "<bsonic.BatchWriter of 6 writes>"
    assert len(batch) == 0
    assert batch.result == bsonic.BatchWriteResult(created=2, updated=2, deleted=1)
    assert calls(models, "bulk_write") == 1
    assert order.is_loaded
    assert account.balance == 10  # an update leaves the instance as it was
    assert (await models.model(Account).get_or_raise(account.id)).balance == 6
    assert await models.model(Cart).get(cart.id) is None
    assert not cart.is_loaded
    assert (await members.get_or_raise(changed.id)).name == "Changed"
    assert changed.events == ["before_save", "after_save", "before_save", "after_save"]
    assert unchanged.events == ["before_save", "after_save", "before_save"]
    assert new.is_loaded
    # The instance's version is the one stored: it saves again.
    changed.name = "Again"
    await changed.save()
    # A flush with nothing queued sends nothing.
    assert await batch.flush() == bsonic.BatchWriteResult()
    assert calls(models, "bulk_write") == 1


async def test_each_write_of_a_batch_fails_with_the_error_of_its_method(
    models: bsonic.Client, members: bsonic.Repository[Member]
) -> None:
    taken = await members.create(Member(email="taken@example.com"))
    stale = await members.create(Member(email="stale@example.com"))
    gone = await members.create(Member(email="gone@example.com"))
    full = await members.create(Member(email="full@example.com", visits=9))
    guarded = await members.create(Member(email="guarded@example.com", name="Ada"))
    renamed = await members.create(Member(email="renamed@example.com"))
    await members.collection.update_one({"_id": stale.id}, {"$set": {"version": "another"}})
    await members.collection.delete_one({"_id": gone.id})
    renamed.email = "taken@example.com"
    stale.name = "Stale"
    batch = models.batch_writer()
    batch.save(stale)
    batch.update(gone, Member.visits.increment())
    batch.update(full, Member.visits.increment(5))
    batch.delete(guarded, condition=Member.name == "Bob")
    batch.save(renamed)
    batch.update(taken, Member.visits.increment())
    with pytest.raises(bsonic.BatchWriteError) as caught:
        await batch.flush()
    error = caught.value
    assert [failed.target for failed in error.failed] == [stale, gone, full, guarded, renamed]
    errors = [failed.error for failed in error.failed]
    assert isinstance(errors[0], bsonic.VersionConflictError)
    assert isinstance(errors[1], bsonic.DocumentNotFoundError)
    assert isinstance(errors[2], bsonic.ValidationError)
    assert "visits" in str(errors[2])
    assert type(errors[3]) is bsonic.ConditionalCheckFailedError
    assert isinstance(errors[4], bsonic.UniqueConstraintError)
    assert errors[4].fields == ("email",)
    assert error.result == bsonic.BatchWriteResult(updated=1)
    assert batch.result == error.result
    assert len(batch) == 0  # what was sent is no longer queued
    assert (await members.get_or_raise(taken.id)).visits == 1
    assert (await members.get_or_raise(full.id)).visits == 9
    assert await members.get(guarded.id) is not None
    assert stale.events == ["before_save", "after_save", "before_save"]  # no after_save


async def queue_and_raise(batch: bsonic.BatchWriter, member: bsonic.Model) -> None:
    async with batch:
        batch.create(member)
        raise RuntimeError("stop")


async def test_a_batch_writer_sends_nothing_when_its_block_raises(
    models: bsonic.Client, members: bsonic.Repository[Member]
) -> None:
    member = Member(email="ada@example.com")
    batch = models.batch_writer()
    with pytest.raises(RuntimeError, match="stop"):
        await queue_and_raise(batch, member)
    assert len(batch) == 1
    assert await members.get(member.id) is None
    assert await batch.flush() == bsonic.BatchWriteResult(created=1)
    assert await members.get(member.id) is not None


async def test_a_batch_writer_upserts_an_instance(models: bsonic.Client, members: bsonic.Repository[Member]) -> None:
    member = Member(email="upserted@example.com", name="Ada")
    async with models.batch_writer() as batch:
        batch.update(member, Member.visits.increment(2), upsert=True)
    assert batch.result == bsonic.BatchWriteResult(created=1)
    read = await members.get_or_raise(member.id)
    assert (read.email, read.name, read.visits) == ("upserted@example.com", "Ada", 2)


async def test_an_ordered_batch_writer_applies_its_writes_in_order(models: bsonic.Client) -> None:
    carts = models.model(Cart)
    cart = Cart(items=["a"])
    other = await carts.create(Cart())
    async with models.batch_writer(ordered=True) as batch:
        batch.create(cart)
        batch.update(other, Cart.items.append(["b"]))
        batch.put(cart2 := Cart(items=["c"]))
    assert batch.result == bsonic.BatchWriteResult(created=2, updated=1)
    assert (await carts.get_or_raise(other.id)).items == ["b"]
    assert cart2.is_loaded


async def test_an_ordered_batch_stops_at_a_write_that_matched_nothing(models: bsonic.Client) -> None:
    # MongoDB goes on after a write that matched nothing, which is no error to it: the batch sends
    # the writes after one only once it knows that it did not fail.
    accounts, carts = models.model(Account), models.model(Cart)
    account = await accounts.create(Account(owner="ada", balance=5))
    transfer = Cart(items=["transfer"])
    batch = models.batch_writer(ordered=True)
    batch.update(account, Account.balance.decrement(1), condition=Account.owner == "bob")
    batch.create(transfer)
    with pytest.raises(bsonic.BatchWriteError) as caught:
        await batch.flush()
    error = caught.value
    assert [(failed.kind, failed.target) for failed in error.failed] == [("update", account)]
    assert type(error.failed[0].error) is bsonic.ConditionalCheckFailedError
    assert [(unsent.kind, unsent.target) for unsent in error.unsent] == [("create", transfer)]
    assert error.result == bsonic.BatchWriteResult()
    assert await carts.get(transfer.id) is None
    assert (await accounts.get_or_raise(account.id)).balance == 5


async def test_an_ordered_batch_goes_on_after_a_delete_of_a_document_that_is_gone(
    models: bsonic.Client, members: bsonic.Repository[Member]
) -> None:
    gone = await members.create(Member(email="gone@example.com"))
    await members.collection.delete_one({"_id": gone.id})
    stale = await members.create(Member(email="stale@example.com"))
    other = await members.get_or_raise(stale.id)
    other.name = "Other"
    await other.save()
    stale.name = "Stale"
    later = Member(email="later@example.com")
    before = calls(models, "bulk_write")
    batch = models.batch_writer(ordered=True)
    batch.delete(gone)  # checks the version read: its document is gone, which is no error
    batch.save(stale)  # the version read is stale: the batch stops here
    batch.create(later)
    with pytest.raises(bsonic.BatchWriteError) as caught:
        await batch.flush()
    error = caught.value
    assert calls(models, "bulk_write") - before == 2  # a part ends at each write that may match nothing
    assert [(failed.kind, failed.target) for failed in error.failed] == [("save", stale)]
    assert isinstance(error.failed[0].error, bsonic.VersionConflictError)
    assert [unsent.target for unsent in error.unsent] == [later]
    assert error.result == bsonic.BatchWriteResult()
    assert await members.get(later.id) is None
    assert (await members.get_or_raise(stale.id)).name == "Other"


# ---- failures of the request ----------------------------------------------------------------------


async def test_writes_applied_without_the_write_concern_acknowledgement(
    models: bsonic.Client, members: bsonic.Repository[Member], fail_points: FailPoints
) -> None:
    await members.create(Member(email="first@example.com"))  # the collection exists
    batch = [Member(email="a@example.com"), Member(email="b@example.com")]
    concern = {"code": 64, "codeName": "WriteConcernFailed", "errmsg": "waiting for replication timed out"}
    async with fail_points.fail(["insert", "bulkWrite"], writeConcernError=concern):
        with pytest.raises(bsonic.BatchWriteError) as caught:
            await members.batch_create(batch)
    error = caught.value
    assert error.failed == ()
    assert isinstance(error.write_concern_error, bsonic.WriteConcernError)
    assert error.write_concern_error.code == 64
    assert error.result == bsonic.BatchWriteResult(created=2)
    assert "not acknowledged as the write concern asks" in str(error)
    for member in batch:  # applied: bound, and their hooks ran
        assert member.is_loaded
        assert member.events == ["before_save", "after_save"]
        assert await members.get(member.id) is not None


async def test_writes_of_several_kinds_applied_without_the_write_concern_acknowledgement(
    models: bsonic.Client, members: bsonic.Repository[Member], fail_points: FailPoints
) -> None:
    # Not inserts alone: one bulkWrite command on 8.0 and later; on 7.0 the insert is refused
    # the acknowledgement, and the delete is a request of its own.
    old = await members.create(Member(email="old@example.com"))
    new = Member(email="new@example.com")
    concern = {"code": 64, "codeName": "WriteConcernFailed", "errmsg": "waiting for replication timed out"}
    batch = models.batch_writer()
    batch.create(new)
    batch.delete(old)
    async with fail_points.fail(["insert", "bulkWrite"], writeConcernError=concern):
        with pytest.raises(bsonic.BatchWriteError) as caught:
            await batch.flush()
    error = caught.value
    assert error.failed == ()
    assert isinstance(error.write_concern_error, bsonic.WriteConcernError)
    assert error.write_concern_error.code == 64
    assert error.result == bsonic.BatchWriteResult(created=1, deleted=1)
    assert new.is_loaded
    assert not old.is_loaded
    assert await members.get(new.id) is not None
    assert await members.get(old.id) is None


async def test_writes_whose_answer_is_lost_have_unknown_outcomes(
    mongodb_uri: str, app_name: str, database: bsonic.Database, fail_points: FailPoints
) -> None:
    # Set up without the timeout: a new client's first write (discovering the server, creating
    # the collection) may take longer than it on a loaded machine.
    await database["members"].insert_one({"_id": 0, "email": "first@example.com"})
    async with bsonic.Client(mongodb_uri, app_name=app_name, default_database=database.name, timeout=0.5) as client:
        members = client.model(Member)
        assert await members.collection.find_one({"_id": 0}) is not None
        await client.server_version()
        batch = [Member(email="a@example.com"), Member(email="b@example.com")]
        # Turning the fail point off waits for the blocked command: block it no longer than needed.
        async with fail_points.fail(["insert", "bulkWrite"], blockConnection=True, blockTimeMS=1500):
            with pytest.raises(bsonic.BatchWriteError) as caught:
                await members.batch_create(batch)
        error = caught.value
        assert [failed.target for failed in error.failed] == batch
        for failed in error.failed:
            assert isinstance(failed.error, bsonic.WriteOutcomeUnknownError)
            assert not failed.error.retryable
            assert isinstance(failed.error.__cause__, bsonic.OperationTimeoutError)
        assert error.result == bsonic.BatchWriteResult()
        assert not batch[0].is_loaded
        assert batch[0].events == ["before_save"]
        # The server applied them after all: "unknown" means "maybe applied".
        for _ in range(50):
            if await members.collection.count_documents({"_id": {"$in": [member.id for member in batch]}}) == 2:
                break
            await asyncio.sleep(0.1)
        else:
            pytest.fail("the writes whose answer was lost were not applied")


# ---- cancelled batches (design section 6.7) -------------------------------------------------------


async def test_a_cancelled_batch_finishes_what_it_sent_and_its_instances_remember_it(
    models: bsonic.Client, fail_points: FailPoints
) -> None:
    reported: asyncio.Queue[bsonic.Event] = asyncio.Queue()
    models.on("operation.cancelled", reported.put_nowait)
    accounts = models.model(Account)
    paid = await accounts.create(Account(owner="ada", balance=1))
    # One bulkWrite command on MongoDB 8.0 and later; before, an insert and an update, sent concurrently.
    commands = 1 if await models.server_version() >= (8, 0) else 2  # known before the batch
    new = [Account(owner="grace"), Account(owner="alan")]
    async with fail_points.fail(
        ["bulkWrite", "insert", "update"], times=commands, blockConnection=True, blockTimeMS=1000
    ):
        batch = models.batch_writer()
        for account in new:
            batch.create(account)
        batch.update(paid, Account.balance.increment(5))
        await cancel_once_held(batch.flush(), fail_points, commands=commands)
        event = await cancelled_event(reported)
    assert (event.fields["operation"], event.fields["outcome"]) == ("bulk_write", "applied")
    counts = {name: event.fields[name] for name in ("applied", "refused", "unknown", "unsent")}
    assert counts == {"applied": "3", "refused": "0", "unknown": "0", "unsent": "0"}
    assert event.fields["database"] == accounts.collection.database.name
    assert await accounts.find().count() == 3
    assert (await stored(models, Account, paid.id) or {})["balance"] == 6  # applied once
    # As after a cancelled write of one document, the instances are as before, and remember the writes.
    assert not new[0].is_loaded
    assert await accounts.create(new[0]) is new[0]  # applied: settled, not sent again
    assert new[0].is_loaded
    with pytest.raises(bsonic.WriteOutcomeUnknownError, match=r"refresh\(\) the instance"):
        await accounts.update(paid, Account.balance.increment(5))  # unversioned: it cannot tell
    await accounts.refresh(paid)
    assert paid.balance == 6
    assert await accounts.find().count() == 3
    assert reported.empty()


@pytest.mark.server("needs a pool of one connection: the in-memory MongoDB has no connections")
async def test_a_cancelled_batch_never_sends_the_commands_it_had_not_sent(
    mongodb_uri: str, app_name: str, database: bsonic.Database, fail_points: FailPoints
) -> None:
    await database["accounts"].insert_one({"_id": 0, "owner": "first"})
    async with bsonic.Client(mongodb_uri, app_name=app_name, default_database=database.name, max_pool_size=1) as client:
        reported: asyncio.Queue[bsonic.Event] = asyncio.Queue()
        client.on("operation.cancelled", reported.put_nowait)
        assert await client.model(Account).collection.find_one({"_id": 0}) is not None  # the only connection
        accounts = [Account(owner="grace"), Account(owner="alan")]
        carts = [Cart(items=["book"])]
        # Inserts into two collections: two insert commands on every version, sent concurrently; the first
        # holds the pool's only connection, and the second waits for it.
        # Long enough that the cancellation comes while the first is held, on a loaded machine too.
        async with fail_points.fail(["insert"], times=2, blockConnection=True, blockTimeMS=1000):
            batch = client.batch_writer()
            for instance in [*accounts, *carts]:
                batch.create(instance)
            await cancel_once_held(batch.flush(), fail_points)
            event = await cancelled_event(reported)
        stored_accounts = await client.model(Account).collection.count_documents({"_id": {"$ne": 0}})
        stored_carts = await client.model(Cart).collection.count_documents({})
        assert 0 in (stored_accounts, stored_carts), "the command that was not sent yet was never sent"
        applied = stored_accounts + stored_carts
        assert applied in (len(accounts), len(carts))
        assert (event.fields["outcome"], event.fields["applied"], event.fields["unsent"]) == (
            "applied",
            str(applied),
            str(len(accounts) + len(carts) - applied),
        )
        # Every instance remembers its write; one that was not sent is sent again by its next write.
        for instance in [*accounts, *carts]:
            assert await client.model(type(instance)).create(instance) is instance
        assert await client.model(Account).collection.count_documents({}) == 3
        assert await client.model(Cart).collection.count_documents({}) == 1


async def test_a_cancelled_insert_many_of_several_commands_finishes_the_command_it_sent(
    client: bsonic.Client, collection: bsonic.Collection, fail_points: FailPoints
) -> None:
    reported: asyncio.Queue[bsonic.Event] = asyncio.Queue()
    client.on("operation.cancelled", reported.put_nowait)
    await collection.insert_one({"_id": -1})
    # More documents than an insert command takes (100,000): two commands.
    documents = [{"_id": n} for n in range(100_001)]
    async with fail_points.fail(["insert"], blockConnection=True, blockTimeMS=800):  # the first command
        task = asyncio.ensure_future(collection.insert_many(documents))
        await fail_points.entered()  # the first command is sent, and held (encoding it may take a while)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        event = await cancelled_event(reported)
    assert (event.fields["operation"], event.fields["outcome"]) == ("insert_many", "applied")
    assert (event.fields["applied"], event.fields["unsent"]) == ("100000", "1")
    assert await collection.count_documents({"_id": {"$gte": 0}}) == 100_000
    assert await collection.find_one({"_id": 100_000}) is None  # its command was never sent


@pytest.mark.parametrize("cancel", [cancel_once_answered, cancel_once_handed_over])
async def test_a_batch_cancelled_once_it_finished_is_reported_and_remembered(
    models: bsonic.Client, cancel: Callable[[Awaitable[object], bsonic.Client], Awaitable[None]]
) -> None:
    reported: asyncio.Queue[bsonic.Event] = asyncio.Queue()
    models.on("operation.cancelled", reported.put_nowait)
    accounts = models.model(Account)
    paid = await accounts.create(Account(owner="ada", balance=1))
    await models.server_version()  # known before the batch: it sends its writes in its first step
    new = Account(owner="grace")
    batch = models.batch_writer()
    batch.create(new)
    batch.update(paid, Account.balance.increment(5))
    await cancel(batch.flush(), models)
    event = await asyncio.wait_for(reported.get(), 10)
    assert (event.fields["operation"], event.fields["outcome"]) == ("bulk_write", "applied")
    assert event.fields["database"] == accounts.collection.database.name
    counts = {name: event.fields[name] for name in ("applied", "refused", "unknown", "unsent")}
    assert counts == {"applied": "2", "refused": "0", "unknown": "0", "unsent": "0"}
    assert not new.is_loaded
    assert await accounts.create(new) is new  # applied: settled, not sent again
    with pytest.raises(bsonic.WriteOutcomeUnknownError, match=r"refresh\(\) the instance"):
        await accounts.update(paid, Account.balance.increment(5))
    await accounts.refresh(paid)
    assert paid.balance == 6
    assert await accounts.find().count() == 2
    assert reported.empty()


# ---- earlier writes whose outcome is unknown (design section 6.7) -----------------------------------


async def test_a_batch_settles_an_earlier_write_it_finds_applied_and_does_not_send_it_again(
    models: bsonic.Client, members: bsonic.Repository[Member]
) -> None:
    accounts = models.model(Account)
    member = await members.create(Member(email="ada@example.com"))
    gone = await accounts.create(Account(owner="old"))
    new = Account(owner="grace")
    # Each write is applied, and cancelled once its answer came: its instance remembers it.
    await cancel_once_answered(members.update(member, Member.visits.increment()), models)
    await cancel_once_answered(accounts.create(new), models)
    await cancel_once_answered(accounts.delete(gone), models)
    assert member.visits == 0
    assert not new.is_loaded
    batch = models.batch_writer()
    batch.update(member, Member.visits.increment())  # the same update: done
    batch.create(new)
    batch.delete(gone)
    created = Account(owner="alan")
    batch.create(created)
    result = await batch.flush()
    assert result == bsonic.BatchWriteResult(created=2, updated=1, deleted=1, found_applied=3)
    assert result.written == 4
    assert member.visits == 1  # as the update left the document
    assert (await stored(models, Member, member.id) or {})["visits"] == 1  # applied once
    assert new.is_loaded
    assert created.is_loaded
    assert await accounts.find().count() == 2
    assert await stored(models, Account, gone.id) is None
    # Settled: the instances' next writes are their own.
    await members.update(member, Member.visits.increment())
    assert (await stored(models, Member, member.id) or {})["visits"] == 2


async def test_a_batch_sends_an_earlier_write_it_finds_was_not_applied(
    models: bsonic.Client, members: bsonic.Repository[Member], fail_points: FailPoints
) -> None:
    accounts = models.model(Account)
    new = Account(owner="grace")
    member = await members.create(Member(email="ada@example.com"))
    async with fail_points.fail(["insert", "findAndModify"], times=4, closeConnection=True):  # the retries' too
        with pytest.raises(bsonic.WriteOutcomeUnknownError):
            await accounts.create(new)
        with pytest.raises(bsonic.WriteOutcomeUnknownError):
            await members.update(member, Member.visits.increment())
    result = await accounts.batch_create([new])  # read: not there, so it is sent
    assert result == bsonic.BatchWriteResult(created=1)
    async with models.batch_writer() as batch:
        batch.update(member, Member.visits.increment())  # read: its version is not the update's
    assert batch.result == bsonic.BatchWriteResult(updated=1)
    assert (await stored(models, Member, member.id) or {})["visits"] == 1
    assert await accounts.find().count() == 1


@pytest.mark.parametrize("ordered", [False, True])
async def test_a_batch_does_not_send_a_write_whose_earlier_one_is_still_unknown(
    models: bsonic.Client, ordered: bool
) -> None:
    accounts = models.model(Account)
    paid = await accounts.create(Account(owner="ada", balance=1))
    await cancel_once_answered(accounts.update(paid, Account.balance.increment(5)), models)  # applied, unversioned
    first, last = Account(owner="grace"), Account(owner="alan")
    batch = models.batch_writer(ordered=ordered)
    batch.create(first)
    batch.update(paid, Account.balance.increment(5))  # queued: the batch settles it as it is sent
    batch.create(last)
    with pytest.raises(bsonic.BatchWriteError) as caught:
        await batch.flush()
    (failure,) = caught.value.failed
    assert (failure.kind, failure.target) == ("update", paid)
    error = failure.error
    assert isinstance(error, bsonic.WriteOutcomeUnknownError)
    assert "Account has no version" in str(error)
    assert isinstance(error.document, Account)
    assert (error.document.id, error.document.balance) == (paid.id, 6)  # as stored: applied once
    assert error.document is not paid
    if ordered:  # it stops there
        assert [write.target for write in caught.value.unsent] == [last]
        assert caught.value.result == bsonic.BatchWriteResult(created=1)
    else:
        assert caught.value.unsent == ()
        assert caught.value.result == bsonic.BatchWriteResult(created=2)
    assert len(batch) == 0  # settled: no longer queued
    assert (await stored(models, Account, paid.id) or {})["balance"] == 6
    await accounts.refresh(paid)
    assert await accounts.update(paid, Account.balance.increment(5)) is paid
    assert paid.balance == 11


async def test_an_unknown_outcome_found_unknown_again_carries_the_document_as_stored(
    models: bsonic.Client, fail_points: FailPoints
) -> None:
    accounts = models.model(Account)
    paid = await accounts.create(Account(owner="ada", balance=1))
    async with fail_points.fail(["findAndModify"], times=2, closeConnection=True):
        with pytest.raises(bsonic.WriteOutcomeUnknownError) as lost:
            await accounts.update(paid, Account.balance.increment(5))
    assert lost.value.document is None  # nothing was read
    with pytest.raises(bsonic.WriteOutcomeUnknownError, match=r"\.document is the document as stored") as again:
        await accounts.update(paid, Account.balance.increment(5))
    assert isinstance(again.value.document, Account)
    assert (again.value.document.id, again.value.document.balance) == (paid.id, 1)  # not applied, as it happens
    assert again.value.document is not paid


async def test_a_batch_whose_settling_fails_sends_nothing(
    models: bsonic.Client, members: bsonic.Repository[Member], fail_points: FailPoints
) -> None:
    accounts = models.model(Account)
    member = await members.create(Member(email="ada@example.com"))
    await cancel_once_answered(members.update(member, Member.visits.increment()), models)  # applied
    other = Account(owner="grace")
    batch = models.batch_writer()
    batch.create(other)
    batch.update(member, Member.name.set("Ada"))
    # The read that settles the update fails: nothing is sent, and the writes stay queued.
    async with fail_points.fail(["find"], errorCode=2):
        with pytest.raises(bsonic.BsonicError):
            await batch.flush()
    assert len(batch) == 2
    assert not other.is_loaded
    assert await accounts.find().count() == 0
    # The update was applied, and changed a field that the instance has unsaved changes of: the
    # batch raises with the write's place, and keeps the others queued.
    member.visits = 7
    with pytest.raises(ValueError, match="changed visits, which the instance has unsaved changes") as caught:
        await batch.flush()
    assert caught.value.__notes__ == ["(write 1 of the batch: update() of a Member)"]
    assert len(batch) == 1
    assert await accounts.find().count() == 0
    assert await batch.flush() == bsonic.BatchWriteResult(created=1)
    assert other.is_loaded
    assert (await stored(models, Member, member.id) or {})["name"] == ""  # never sent


async def test_batch_create_put_and_delete_settle_their_instances_earlier_writes(models: bsonic.Client) -> None:
    accounts = models.model(Account)
    new, gone = Account(owner="grace"), await accounts.create(Account(owner="old"))
    await cancel_once_answered(accounts.create(new), models)  # applied, and remembered
    await cancel_once_answered(accounts.delete(gone), models)
    # Found applied: done, not sent again, and counted.
    created = Account(owner="alan")
    assert await accounts.batch_create([new, created]) == bsonic.BatchWriteResult(created=2, found_applied=1)
    assert new.is_loaded
    assert created.is_loaded
    assert await accounts.batch_delete([gone]) == bsonic.BatchWriteResult(deleted=1, found_applied=1)
    assert await accounts.find().count() == 2
    # An update of a model without a version, still unknown: an ordered batch stops at it.
    paid = await accounts.create(Account(owner="ada", balance=1))
    await cancel_once_answered(accounts.update(paid, Account.balance.increment(5)), models)
    paid.balance = 2
    last = Account(owner="hedy")
    with pytest.raises(bsonic.BatchWriteError) as caught:
        await accounts.batch_put([paid, last], ordered=True)
    (failure,) = caught.value.failed
    assert (failure.kind, failure.target) == ("put", paid)
    assert isinstance(failure.error, bsonic.WriteOutcomeUnknownError)
    assert isinstance(failure.error.document, Account)
    assert failure.error.document.balance == 6
    assert [write.target for write in caught.value.unsent] == [last]
    assert caught.value.result == bsonic.BatchWriteResult()
    assert (await stored(models, Account, paid.id) or {})["balance"] == 6  # the put was not sent
    assert await accounts.get(last.id) is None


async def test_a_batch_settles_a_cancelled_write_once_the_core_finished_it(
    models: bsonic.Client, fail_points: FailPoints
) -> None:
    # A write cancelled once it was sent goes on until the server answers: settling it reads only
    # then, or the read comes first, finds it not applied, and sends it again (#101).
    accounts = models.model(Account)
    new, gone = Account(owner="ada"), await accounts.create(Account(owner="grace"))
    async with fail_points.fail(["insert"], blockConnection=True, blockTimeMS=500):
        await cancel_once_held(accounts.create(new), fail_points)
        batch = models.batch_writer()
        batch.create(new)
        async with asyncio.timeout(30):
            assert await batch.flush() == bsonic.BatchWriteResult(created=1, found_applied=1)
    assert new.is_loaded
    async with fail_points.fail(["findAndModify"], blockConnection=True, blockTimeMS=500):  # what delete() sends
        await cancel_once_held(accounts.delete(gone), fail_points)
        async with asyncio.timeout(30):
            assert await accounts.batch_delete([gone]) == bsonic.BatchWriteResult(deleted=1, found_applied=1)
    assert [account.id for account in await accounts.find().all()] == [new.id]


async def test_a_batch_that_raises_before_it_sends_names_the_writes_it_found_done(
    models: bsonic.Client, members: bsonic.Repository[Member]
) -> None:
    created = Member(email="ada@example.com")
    await cancel_once_answered(members.create(created), models)  # applied
    member = await members.create(Member(email="grace@example.com"))
    await cancel_once_answered(members.update(member, Member.visits.increment()), models)  # applied
    member.visits = 7  # unsaved, of the field the update changed
    with pytest.raises(ValueError, match="changed visits") as caught:
        await members.batch_create([created, member])
    assert caught.value.__notes__ == [
        "(write 1 of the batch: create() of a Member)",
        "(an earlier attempt had applied write 0 (create() of a Member) of the batch, as settling found: done, "
        "and not to be sent again)",
    ]
    assert created.is_loaded  # settled: created
    assert await members.find().count() == 2
    # A write that cannot be prepared (a hook raises) after those found done names them too.
    tickets = models.model(Ticket)
    first, second = Ticket(title="first"), Ticket(title="second")
    await cancel_once_answered(tickets.create(first), models)
    await cancel_once_answered(tickets.create(second), models)
    with pytest.raises(ValueError, match="a refused title") as refusal:
        await tickets.batch_create([first, Ticket(title="refused"), second])
    assert refusal.value.__notes__ == [
        "(write 1 of the batch: create() of a Ticket)",
        "(an earlier attempt had applied writes 0 (create() of a Ticket) and 2 (create() of a Ticket) of the batch, "
        "as settling found: done, and not to be sent again)",
    ]
    assert await tickets.find().count() == 2


async def test_a_batch_cancelled_while_it_settles_keeps_the_writes_it_found_done(models: bsonic.Client) -> None:
    gated = models.model(Gated)
    done, waiting, other = Gated(title="done"), Gated(title="waiting"), Gated(title="other")
    await cancel_once_answered(gated.create(done), models)  # applied
    await cancel_once_answered(gated.create(waiting), models)

    async def cancelled_in_the_hook(call: Awaitable[Any], entered: asyncio.Event) -> asyncio.CancelledError:
        task = asyncio.ensure_future(call)
        waiting = asyncio.ensure_future(entered.wait())
        await asyncio.wait((task, waiting), timeout=30, return_when=asyncio.FIRST_COMPLETED)
        if not waiting.done():
            waiting.cancel()
            if not task.done():
                task.cancel()
                pytest.fail("the after_save hook did not start within 30 s")
            pytest.fail(f"the call ended before its after_save hook started: {task.exception() or task.result()!r}")
        task.cancel()
        async with asyncio.timeout(30):
            with pytest.raises(asyncio.CancelledError) as caught:
                await task
        return caught.value

    batch = models.batch_writer()
    batch.create(done)
    batch.delete(waiting)  # settling finds its create applied, and the after_save it runs waits
    batch.create(other)
    await cancelled_in_the_hook(batch.flush(), waiting.gate())
    # The write found done is counted and not queued again; the delete, still to send once its
    # instance was settled, stays queued with the others.
    assert batch.result == bsonic.BatchWriteResult(created=1, found_applied=1)
    assert len(batch) == 2
    assert await batch.flush() == bsonic.BatchWriteResult(created=1, deleted=1)
    assert await gated.find().count() == 2
    assert await gated.get(waiting.id) is None

    # A write found done whose hook is cancelled is done too: batch_create() names both.
    first, second = Gated(title="first"), Gated(title="second")
    await cancel_once_answered(gated.create(first), models)
    await cancel_once_answered(gated.create(second), models)
    cancelled = await cancelled_in_the_hook(gated.batch_create([first, second]), second.gate())
    assert cancelled.__notes__ == [
        "(write 1 of the batch: create() of a Gated)",
        "(an earlier attempt had applied writes 0 (create() of a Gated) and 1 (create() of a Gated) of the batch, "
        "as settling found: done, and not to be sent again)",
    ]
    assert await gated.find().count() == 4


# ---- middleware and usage records ------------------------------------------------------------------


async def test_middleware_sees_the_database_of_each_write_of_a_batch_writer(
    client: bsonic.Client, models: bsonic.Client, database: bsonic.Database
) -> None:
    other = client[f"{database.name}_x"]

    class Entry(bsonic.Model, collection="entries", database=other.name):
        note: Attr[str]

    seen: list[tuple[str, str | None, str | None, type | None]] = []

    async def tenant_guard(request: bsonic.Request, call_next: bsonic.CallNext) -> bsonic.Response:
        seen.append((request.operation, request.database, request.collection, request.model))
        if request.database is not None and request.database != database.name:
            raise PermissionError(f"{request.operation} on {request.database}")
        return await call_next(request)

    remove = models.use(tenant_guard)
    try:
        account, entry, cart = Account(owner="ada"), Entry(note="a"), Cart(items=["pen"])
        batch = models.batch_writer()
        batch.create(account)
        batch.create(entry)
        batch.create(cart)
        with pytest.raises(bsonic.BatchWriteError) as caught:
            await batch.flush()
        assert isinstance(caught.value.__cause__, PermissionError)
        assert [write.target for write in caught.value.unsent] == [entry]
        assert caught.value.result == bsonic.BatchWriteResult(created=2)
        assert seen == [
            ("bulk_write", database.name, None, None),  # the database of the collections it writes to
            ("bulk_write", other.name, "entries", Entry),
        ]
        assert account.is_loaded
        assert cart.is_loaded
        assert not entry.is_loaded
        assert await client[other.name]["entries"].find_one({}) is None
        # The writes to one collection name it, and their model.
        seen.clear()
        await models.model(Account).batch_create([Account(owner="b")])
        async with models.batch_writer() as writer:
            writer.create(Account(owner="c"))
        assert seen == [("bulk_write", database.name, "accounts", Account)] * 2
    finally:
        remove()
        await other.drop()


async def failing_audit(request: bsonic.Request, call_next: bsonic.CallNext) -> bsonic.Response:
    """Middleware that raises after the server applied a batch's writes."""
    response = await call_next(request)
    if request.operation == "bulk_write" and request.database is not None and not request.database.endswith("_x"):
        raise RuntimeError("the audit failed after the write")
    return response


@pytest.mark.parametrize("ordered", [False, True])
async def test_writes_answered_before_middleware_raised_are_never_sent_again(
    models: bsonic.Client, members: bsonic.Repository[Member], ordered: bool
) -> None:
    member = await members.create(Member(email="counted@example.com"))
    new = Member(email="new@example.com")
    batch = models.batch_writer(ordered=ordered)
    batch.create(new)
    batch.update(member, Member.visits.increment())  # one part in order too: it ends there
    remove = models.use(failing_audit)
    try:
        with pytest.raises(RuntimeError, match="the audit failed"):
            await batch.flush()
    finally:
        remove()
    # Settled from the server's answer: written, bound, hooks run, counted, and no longer queued.
    assert len(batch) == 0
    assert batch.result == bsonic.BatchWriteResult(created=1, updated=1)
    assert new.is_loaded
    assert new.events == ["before_save", "after_save"]
    assert member.events[-2:] == ["before_update", "after_update"]
    assert await batch.flush() == bsonic.BatchWriteResult()  # sends nothing again
    assert (await members.get_or_raise(member.id)).visits == 1
    assert await members.collection.count_documents({"email": "new@example.com"}) == 1


@pytest.mark.parametrize("ordered", [False, True])
async def test_batch_create_settles_what_the_server_answered_before_middleware_raised(
    models: bsonic.Client, members: bsonic.Repository[Member], ordered: bool
) -> None:
    batch = [Member(email="m1@example.com"), Member(email="m2@example.com")]
    remove = models.use(failing_audit)
    try:
        with pytest.raises(RuntimeError, match="the audit failed"):
            await members.batch_create(batch, ordered=ordered)
    finally:
        remove()
    assert all(member.is_loaded for member in batch)
    assert [member.events for member in batch] == [["before_save", "after_save"]] * 2
    assert await members.collection.count_documents({}) == 2


@pytest.mark.parametrize("ordered", [False, True])
async def test_a_batch_over_two_databases_settles_the_part_whose_middleware_raised(
    client: bsonic.Client, models: bsonic.Client, database: bsonic.Database, ordered: bool
) -> None:
    other = client[f"{database.name}_x"]

    class Entry(bsonic.Model, collection="entries", database=other.name):
        note: Attr[str]

    account, entry = Account(owner="ada"), Entry(note="a")
    batch = models.batch_writer(ordered=ordered)
    batch.create(account)  # the middleware raises after this database's answer
    batch.create(entry)
    remove = models.use(failing_audit)
    try:
        if ordered:
            # An ordered batch stops after that part: the next is not sent.
            with pytest.raises(bsonic.BatchWriteError) as caught:
                await batch.flush()
            assert isinstance(caught.value.__cause__, RuntimeError)
            assert [write.target for write in caught.value.unsent] == [entry]
            assert caught.value.failed == ()
        else:
            # Each database's part goes on its own: both are written.
            with pytest.raises(RuntimeError, match="the audit failed"):
                await batch.flush()
    finally:
        remove()
        written = await client[other.name]["entries"].count_documents({})
        await other.drop()
    assert account.is_loaded
    assert await models.model(Account).collection.count_documents({}) == 1
    assert entry.is_loaded is not ordered
    assert written == (0 if ordered else 1)
    assert batch.result == bsonic.BatchWriteResult(created=1 if ordered else 2)
    assert len(batch) == 0


async def test_usage_records_count_what_a_batch_wrote(
    models: bsonic.Client, members: bsonic.Repository[Member]
) -> None:
    batch = [Member(email=f"r{n}@example.com") for n in range(3)]
    with bsonic.collect() as usage:
        await members.batch_create(batch)
    (record,) = usage.records
    assert (record.operation, record.command, record.collection, record.model) == (
        "bulk_write",
        "bulkWrite",
        "members",
        "Member",
    )
    sizes = [len(encode(await stored(models, Member, member.id) or {})) for member in batch]
    assert (record.documents_written, record.bytes_written) == (3, sum(sizes))
    assert (record.attempts, record.retries, record.error) == (1, 0, None)  # one insert command

    account = await models.model(Account).create(Account(owner="ada", balance=10))
    cart = await models.model(Cart).create(Cart(items=["book"]))
    # Known before the batch: a client asks for the server's version (a command) once, when an
    # operation first needs it, and the operation's record counts that command too.
    version = await models.server_version()
    with bsonic.collect() as usage:
        async with models.batch_writer() as writer:
            writer.create(Cart(items=["pen"]))
            writer.update(account, Account.balance.decrement(4))
            writer.delete(cart)
    (record,) = usage.records
    assert (record.database, record.collection, record.model) == (members.collection.database.name, None, None)
    assert record.documents_written == 3
    assert record.bytes_written > 0
    # One bulkWrite command on MongoDB 8.0 and later; before, an insert, an update and a delete.
    commands = 1 if version >= (8, 0) else 3
    assert (record.attempts, record.retries) == (commands, 0)


async def test_a_grown_document_and_a_large_update_raise_document_too_large(models: bsonic.Client) -> None:
    attachments = models.model(Attachment)
    attachment = await attachments.create(Attachment(content=b"small"))
    attachment.content = TOO_LARGE
    with pytest.raises(bsonic.DocumentTooLargeError):
        await attachment.save()
    read = await attachments.get_or_raise(attachment.id)
    with pytest.raises(bsonic.DocumentTooLargeError):
        await read.update(Attachment.content.set(TOO_LARGE))
    with pytest.raises(bsonic.DocumentTooLargeError):
        await attachments.put(Attachment(content=TOO_LARGE))
    # Nothing was changed, and a handler that catches ValidationError still catches it.
    assert (await attachments.get_or_raise(attachment.id)).content == b"small"
    with pytest.raises(bsonic.ValidationError):
        await attachments.create(Attachment(content=TOO_LARGE))


async def test_batch_update_leaves_the_instance_as_it_was_and_the_conflict_says_so(
    models: bsonic.Client, members: bsonic.Repository[Member]
) -> None:
    # #513: a save() after batch.update() raised VersionConflictError blaming "another writer".
    ada = await members.create(Member(email="ada@example.com"))
    async with models.batch_writer() as batch:
        batch.update(ada, Member.visits.increment(3))
    assert ada.visits == 0  # as it was: a bulkWrite returns no documents
    assert (await members.get_or_raise(ada.id)).visits == 3
    ada.name = "Ada"
    with pytest.raises(bsonic.VersionConflictError, match=r"update\(returning=False\) and batch\.update\(\)"):
        await members.save(ada)
    await members.refresh(ada)
    ada.name = "Ada"
    await members.save(ada)
    assert (await members.get_or_raise(ada.id)).visits == 3
