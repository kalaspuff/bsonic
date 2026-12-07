"""``repository=``: the model's calls, sessions, transactions, ``bsonic.use()`` and subclasses go through it."""

from __future__ import annotations

from typing import Any, override

import pytest

import bsonic
from bsonic import Attr, field


class SoftRepository(bsonic.Repository["Soft"]):
    """Leaves out soft-deleted documents of every read; counts what it writes."""

    created = 0

    @override
    def find(self, *conditions: bsonic.Condition | bool) -> bsonic.Query[Any]:
        return super().find(bsonic.F("deleted") == False, *conditions)  # noqa: E712

    @override
    async def get(self, id: Any, /, **shard_key: Any) -> Any:
        found = await super().get(id, **shard_key)
        return None if found is not None and found.deleted else found

    @override
    async def create(self, instance: Any, /) -> Any:
        type(self).created += 1
        return await super().create(instance)

    async def soft_delete(self, soft: Any) -> Any:
        return await self.update(soft, Soft.deleted.set(True))


class Soft(bsonic.Model, collection="soft_things", type_attribute="kind", repository=SoftRepository):
    name: Attr[str]
    deleted: Attr[bool] = field(default=False)


class Hard(Soft, entity="hard"):
    """A polymorphic subclass: inherits the repository."""


class Special(Soft, entity="special"):
    """Another subclass."""


@pytest.fixture(autouse=True)
def count() -> None:
    SoftRepository.created = 0


async def test_the_models_own_calls_go_through_its_repository(models: bsonic.Client) -> None:
    kept = await Soft.create(models, name="kept")
    gone = await Soft.create(models, name="gone")
    assert SoftRepository.created == 2
    await models.model(Soft).soft_delete(gone)  # type: ignore[attr-defined]
    assert type(models.model(Soft)) is SoftRepository
    assert [soft.name for soft in await Soft.find(models).all()] == ["kept"]
    assert await Soft.find(models).count() == 1
    assert await Soft.get(models, gone.id) is None
    assert (await Soft.get(models, kept.id)) is not None
    assert type(object.__getattribute__(kept, "_bsonic_repo")) is SoftRepository  # instances write through it
    kept.name = "renamed"
    await kept.save()
    assert [soft.name for soft in await models.model(Soft).find().all()] == ["renamed"]
    # The plain repository the keyword replaces would have shown both.
    assert await bsonic.Repository(models, Soft).find().count() == 2


async def test_bsonic_use_and_the_default_client_reach_it(models: bsonic.Client) -> None:
    with bsonic.use(models):
        await Soft.create(name="a")
        assert SoftRepository.created == 1
        assert await Soft.find().count() == 1
        soft = await Soft.find().first()
        assert soft is not None
        await soft.update(Soft.deleted.set(True))
        assert await Soft.find().count() == 0
        assert await Soft.get(soft.id) is None


async def test_sessions_and_transactions_use_it(models: bsonic.Client, topology: str) -> None:
    first = await Soft.create(models, name="first")
    async with models.start_session() as session:
        assert type(session.model(Soft)) is SoftRepository
        assert await Soft.find(session).count() == 1
        assert await Soft.get(session, first.id) is not None
        assert type(object.__getattribute__(await Soft.get(session, first.id), "_bsonic_repo")) is SoftRepository
    if topology == "standalone":
        return
    created = Soft(name="in a transaction")

    async def transfer(session: bsonic.Session) -> None:
        await session.model(Soft).soft_delete(first)  # type: ignore[attr-defined]
        assert await Soft.find(session).count() == 0  # the repository's filter, in the transaction
        await Soft.create(session, name="second")

    async with models.start_session() as session:
        await session.run_transaction(transfer)
    async with models.transaction() as tx:
        tx.create(created)
    assert sorted(soft.name for soft in await Soft.find(models).all()) == ["in a transaction", "second"]
    # A transaction prepares its writes through the repository without calling its create().
    assert SoftRepository.created == 2


async def test_polymorphic_subclasses_inherit_it(models: bsonic.Client) -> None:
    assert type(models.model(Hard)) is SoftRepository
    assert models.model(Hard).model_class is Hard
    hard = await Hard.create(models, name="hard")
    await Soft.create(models, name="soft")
    assert [soft.name for soft in await Hard.find(models).all()] == ["hard"]  # its own entities only
    assert sorted(soft.name for soft in await Soft.find(models).all()) == ["hard", "soft"]
    await models.model(Hard).soft_delete(hard)  # type: ignore[attr-defined]
    assert await Hard.find(models).count() == 0
    assert type(models.model(Special)) is SoftRepository
