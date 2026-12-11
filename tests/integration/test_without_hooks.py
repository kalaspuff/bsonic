"""Writes of instances without their hooks: ``without_hooks()`` of repositories, batches and transactions."""

from __future__ import annotations

import asyncio
from datetime import datetime

import pytest

import bsonic
from bsonic import Attr, field
from tests.integration.conftest import cancel_once_answered


class Member(bsonic.Model, collection="hookless_members"):
    email: Attr[str] = field(unique=True)
    plan: Attr[str] = field(default="free")
    seats: Attr[int] = field(default=0)
    updated_at: Attr[datetime] = bsonic.updated_at()
    version: Attr[str] = bsonic.version()

    __slots__ = ("events", "loads")

    def _log(self, event: str) -> None:
        self.events = [*getattr(self, "events", []), event]

    @bsonic.validator
    def paid_plans_have_seats(self) -> None:
        if self.plan != "free" and self.seats < 1:
            raise ValueError("a paid plan has seats")

    @bsonic.before_save
    def saving(self) -> None:
        self._log("before_save")

    @bsonic.after_save
    async def send_welcome(self) -> None:
        await asyncio.sleep(0)
        self._log("send_welcome")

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

    @bsonic.after_load
    def loaded(self) -> None:
        self.loads = getattr(self, "loads", 0) + 1


def events(member: Member) -> list[str]:
    return getattr(member, "events", [])


@pytest.fixture
async def members(models: bsonic.Client) -> bsonic.Repository[Member]:
    await models.ensure_indexes(Member)
    return models.model(Member)


async def test_writes_of_instances_skip_every_hook_and_keep_what_validation_and_bookkeeping_do(
    members: bsonic.Repository[Member],
) -> None:
    quiet = members.without_hooks()
    ada = await quiet.create(Member(email="ada@example.com"))
    assert events(ada) == []
    assert ada.is_loaded
    assert ada.version  # automatic fields are set
    first_version = ada.version
    ada.plan, ada.seats = "team", 3
    await quiet.save(ada)
    assert events(ada) == []
    assert ada.version != first_version
    await quiet.update(ada, Member.seats.increment(1))
    assert (ada.seats, events(ada)) == (4, [])
    await quiet.update(ada, Member.seats.increment(1), returning=False)  # the instance stays as it was
    assert (ada.seats, events(ada)) == (4, [])
    ada.seats = 9
    await quiet.put(ada)
    assert events(ada) == []
    assert (await members.get_or_raise(ada.id)).seats == 9
    deleted = await quiet.delete(ada)
    assert deleted is not None
    assert events(deleted) == []
    assert await members.get(ada.id) is None
    # The repository the clone came from still runs them.
    bob = await members.create(Member(email="bob@example.com"))
    assert events(bob) == ["before_save", "send_welcome"]


async def test_validators_automatic_fields_unique_checks_versions_and_rules_still_apply(
    members: bsonic.Repository[Member],
) -> None:
    quiet = members.without_hooks()
    refused = Member(email="x@example.com")
    refused.plan = "team"  # a paid plan without seats
    with pytest.raises(bsonic.ValidationError, match="a paid plan has seats"):
        await quiet.create(refused)
    ada = await quiet.create(Member(email="ada@example.com"))
    with pytest.raises(bsonic.UniqueConstraintError):
        await quiet.create(Member(email="ada@example.com"))
    with pytest.raises(bsonic.DocumentAlreadyExistsError):
        await quiet.create(Member(id=ada.id, email="other@example.com"))
    # A rule across the fields of an update (the model's validators) runs on its sets.
    with pytest.raises(bsonic.ValidationError, match="a paid plan has seats"):
        await quiet.update(ada, Member.plan.set("team"))
    ada.plan = "team"
    with pytest.raises(bsonic.ValidationError, match="a paid plan has seats"):
        await quiet.save(ada)
    ada.plan = "free"
    # A version that another writer moved on still conflicts.
    other = await members.get_or_raise(ada.id)
    await members.without_hooks().update(other, Member.seats.increment(1))
    ada.seats = 2
    with pytest.raises(bsonic.VersionConflictError):
        await quiet.save(ada)
    assert events(ada) == []


async def test_named_hooks_are_skipped_and_the_others_run(members: bsonic.Repository[Member]) -> None:
    ada = await members.without_hooks("send_welcome").create(Member(email="ada@example.com"))
    assert events(ada) == ["before_save"]
    ada.seats = 1
    await members.without_hooks("saving", "send_welcome").save(ada)
    assert events(ada) == ["before_save"]
    await members.without_hooks("updating").update(ada, Member.seats.increment(1))
    assert events(ada) == ["before_save", "after_update"]
    # Naming hooks adds up, and naming none after naming some skips all.
    both = members.without_hooks("updated").without_hooks("updating")
    await both.update(ada, Member.seats.increment(1))
    assert events(ada) == ["before_save", "after_update"]
    await members.without_hooks("updated").without_hooks().update(ada, Member.seats.increment(1))
    assert events(ada) == ["before_save", "after_update"]
    assert await members.without_hooks("deleting").delete(ada) is not None
    assert events(ada) == ["before_save", "after_update", "after_delete"]


async def test_after_load_hooks_still_run_on_what_a_quiet_repository_reads(
    members: bsonic.Repository[Member],
) -> None:
    ada = await members.without_hooks().create(Member(email="ada@example.com"))
    read = await members.without_hooks().get_or_raise(ada.id)
    assert (read.loads, events(read)) == (1, [])


async def test_instances_read_or_written_by_a_quiet_repository_write_themselves_quietly(
    members: bsonic.Repository[Member],
) -> None:
    quiet = members.without_hooks()
    ada = await quiet.create(Member(email="ada@example.com"))
    ada.seats = 4
    await ada.save()  # bound to the repository that wrote it
    assert events(ada) == []
    read = await members.get_or_raise(ada.id)
    read.seats = 5
    await read.save()  # bound to the repository that read it
    assert events(read) == ["before_save", "send_welcome"]
    for found in await quiet.find().all():
        found.seats += 1
        await found.save()
        assert "before_save" not in events(found)


async def test_batches_of_a_quiet_repository_skip_hooks(members: bsonic.Repository[Member]) -> None:
    quiet = members.without_hooks()
    created = [Member(email=f"{name}@example.com") for name in "abc"]
    result = await quiet.batch_create(created)
    assert result.created == 3
    assert [events(member) for member in created] == [[], [], []]
    for member in created:
        member.seats = 1
    result = await quiet.batch_put(created)
    assert (result.created, result.replaced) == (0, 3)
    assert [events(member) for member in created] == [[], [], []]
    result = await quiet.batch_delete(created[:2])
    assert result.deleted == 2
    assert [events(member) for member in created] == [[], [], []]
    # The same calls of the repository itself run them, and the named ones skip only those.
    more = [Member(email=f"{name}@example.org") for name in "de"]
    await members.without_hooks("send_welcome").batch_create(more)
    assert [events(member) for member in more] == [["before_save"], ["before_save"]]
    await members.batch_delete(more)
    assert [events(member)[-2:] for member in more] == [["before_delete", "after_delete"]] * 2
    # Validators still refuse.
    refused = Member(email="paid@example.com")
    refused.plan = "team"
    with pytest.raises(bsonic.ValidationError, match="a paid plan has seats"):
        await quiet.batch_create([refused])


async def test_a_batch_writer_skips_hooks_for_the_writes_queued_in_the_block(
    models: bsonic.Client, members: bsonic.Repository[Member]
) -> None:
    kept = await members.create(Member(email="kept@example.com"))
    old = await members.create(Member(email="old@example.com"))
    changed = await members.create(Member(email="changed@example.com"))
    for member in (kept, old, changed):
        member.events = []
    first, second, third = (Member(email=f"{name}@example.net") for name in ("first", "second", "third"))
    changed.seats = 3
    async with models.batch_writer() as batch:
        batch.create(first)  # its hooks run
        with batch.without_hooks():
            batch.create(second)
            batch.save(changed)
            batch.delete(old)
            with batch.without_hooks("send_welcome"):  # inside a block of all, still all
                batch.put(third)
        batch.update(kept, Member.seats.increment(1))  # outside the block again
    assert events(first) == ["before_save", "send_welcome"]
    assert [events(member) for member in (second, third, changed, old)] == [[], [], [], []]
    assert events(kept) == ["before_update", "after_update"]  # outside the block, as ever
    assert await members.get(old.id) is None
    assert (await members.get_or_raise(changed.id)).seats == 3
    # Named hooks: only those are skipped, for each model that has them.
    named = Member(email="named@example.net")
    async with models.batch_writer() as batch:
        with batch.without_hooks("send_welcome"):
            batch.create(named)
    assert events(named) == ["before_save"]
    # Validators still run in the block.
    refused = Member(email="paid@example.net")
    refused.plan = "team"
    async with models.batch_writer() as batch:
        with batch.without_hooks():
            batch.create(refused)
        with pytest.raises(bsonic.ValidationError, match="a paid plan has seats"):
            await batch.flush()


async def test_a_batch_writer_block_that_raises_leaves_the_writer_running_hooks_again(
    models: bsonic.Client,
) -> None:
    batch = models.batch_writer()
    with pytest.raises(RuntimeError, match="stop"), batch.without_hooks():
        raise RuntimeError("stop")
    member = Member(email="after@example.com")
    batch.create(member)
    await batch.flush()
    assert events(member) == ["before_save", "send_welcome"]


async def test_a_transaction_skips_hooks_for_the_writes_registered_in_the_block(
    models: bsonic.Client, members: bsonic.Repository[Member], topology: str
) -> None:
    if topology == "standalone":
        pytest.skip("a standalone server has no transactions")
    updated = await members.create(Member(email="updated@example.com"))
    gone = await members.create(Member(email="gone@example.com"))
    saved = await members.create(Member(email="saved@example.com"))
    loud = await members.create(Member(email="loud@example.com"))
    for member in (updated, gone, saved, loud):
        member.events = []
    created, put, named = (Member(email=f"{name}@example.net") for name in ("created", "put", "named"))
    saved.seats = 2
    async with models.transaction() as tx:
        with tx.without_hooks():
            tx.create(created)
            tx.put(put)
            tx.save(saved)
            tx.update(updated, Member.seats.increment(1))
            tx.delete(gone)
        with tx.without_hooks("send_welcome"):
            tx.create(named)
        tx.update(loud, Member.seats.increment(1))
    assert [events(member) for member in (created, put, saved, updated, gone)] == [[]] * 5
    assert events(named) == ["before_save"]
    assert events(loud) == ["before_update", "after_update"]
    assert updated.seats == 1  # bookkeeping and the refill of the instance still happen
    assert not gone.is_loaded
    assert (await members.get_or_raise(saved.id)).seats == 2
    assert created.is_loaded
    # Validators run in the block.
    refused = Member(email="paid@example.net")
    refused.plan = "team"
    tx = models.transaction()
    with tx.without_hooks():
        tx.create(refused)
    with pytest.raises(bsonic.ValidationError, match="a paid plan has seats"):
        await tx.commit()


async def test_a_transaction_of_a_quiet_repositorys_instances_skips_hooks(
    models: bsonic.Client, members: bsonic.Repository[Member], topology: str
) -> None:
    if topology == "standalone":
        pytest.skip("a standalone server has no transactions")
    ada = await members.without_hooks().create(Member(email="ada@example.com"))
    ada.seats = 1
    async with models.transaction() as tx:
        tx.save(ada)  # bound to the quiet repository
    assert events(ada) == []
    async with models.start_session() as session:
        await session.run_transaction(lambda s: s.model(Member).without_hooks().update(ada, Member.seats.increment(1)))
    assert (ada.seats, events(ada)) == (2, [])


async def test_instances_written_in_a_block_are_not_bound_to_a_quiet_repository(
    models: bsonic.Client, members: bsonic.Repository[Member], topology: str
) -> None:
    created, saved = Member(email="created@example.net"), await members.create(Member(email="saved@example.net"))
    async with models.batch_writer() as batch:
        with batch.without_hooks():
            batch.create(created)
            batch.save(saved)
    assert (events(created), events(saved)[-2:]) == ([], ["before_save", "send_welcome"])
    saved.events = []
    for member in (created, saved):
        assert (
            object.__getattribute__(member, "_bsonic_repo") is members
        )  # the repository that wrote it, not its quiet clone
        member.seats += 1
        await member.save()  # outside the block: hooks run
        assert events(member) == ["before_save", "send_welcome"]
    queued, other = await members.get_or_raise(created.id), await members.get_or_raise(saved.id)
    queued.events = other.events = []
    async with models.batch_writer() as batch:
        with batch.without_hooks():
            queued.seats += 1
            batch.save(queued)
        other.seats += 1
        batch.save(other)  # queued outside the block: hooks run
    assert (events(queued), events(other)) == ([], ["before_save", "send_welcome"])
    queued.seats += 1
    batch = models.batch_writer()
    batch.save(queued)  # the block did not leave it quiet
    await batch.flush()
    assert events(queued) == ["before_save", "send_welcome"]
    if topology == "standalone":
        return
    one, two = Member(email="one@example.net"), Member(email="two@example.net")
    async with models.transaction() as tx:
        with tx.without_hooks():
            tx.create(one)
            tx.create(two)
    assert (events(one), events(two)) == ([], [])
    one.seats += 1
    await one.save()
    assert events(one) == ["before_save", "send_welcome"]
    two.seats += 1
    async with models.transaction() as tx:
        tx.save(two)
    assert events(two) == ["before_save", "send_welcome"]


async def test_a_write_whose_outcome_was_unknown_runs_the_hooks_it_was_made_with_when_it_is_settled(
    models: bsonic.Client, members: bsonic.Repository[Member]
) -> None:
    quiet_first = Member(email="quiet@example.com")
    await cancel_once_answered(members.without_hooks().create(quiet_first), models)  # applied, unanswered
    assert await members.create(quiet_first) is quiet_first  # settled by a loud call
    assert events(quiet_first) == []  # the write skipped its hooks: settling it runs none
    loud_first = Member(email="loud@example.com")
    await cancel_once_answered(members.create(loud_first), models)
    assert events(loud_first) == ["before_save"]
    assert await members.without_hooks().create(loud_first) is loud_first  # settled by a quiet call
    assert events(loud_first) == ["before_save", "send_welcome"]  # the hooks the write was made with
