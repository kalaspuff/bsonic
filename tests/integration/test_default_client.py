"""The default client of model calls: ``bsonic.use(client)``, ``set_default_client()``, ``current_client()``."""

from __future__ import annotations

import asyncio
import contextvars
import pickle
import sys
import threading
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Annotated, Any, assert_type, override

import pytest

import bsonic
from bsonic import Attr, ObjectId, field
from tests.integration.conftest import Connect


class Player(bsonic.Model, collection="players"):
    name: Attr[str]
    score: Attr[int] = field(default=0)


class Member(bsonic.PydanticModel, collection="members"):
    handle: Annotated[str, bsonic.Unique()]
    visits: int = 0


#: The id of the player each client of the ``clients`` fixture holds under a name of its own.
P1 = ObjectId()


def inherits_context() -> bool:
    """Whether threads start in a copy of their creator's context (free-threaded Python 3.14+)."""
    return bool(getattr(sys.flags, "thread_inherit_context", False))


@pytest.fixture(autouse=True)
def no_default_client() -> Iterator[None]:
    """Every test starts and ends without a process-wide default (it would leak into other tests)."""
    bsonic.set_default_client(None)
    yield
    bsonic.set_default_client(None)


@pytest.fixture
async def clients(connect: Connect) -> AsyncIterator[tuple[bsonic.Client, bsonic.Client]]:
    """Two clients with databases of their own, each holding player P1 under its own name: "A" and "B"."""
    names = [f"bsonic_default_client_{side}_{uuid.uuid4().hex[:8]}" for side in "ab"]
    async with connect(default_database=names[0]) as a, connect(default_database=names[1]) as b:
        for each, name in ((a, "A"), (b, "B")):
            await each.model(Player).create(Player(id=P1, name=name))
        yield a, b
        for each, name in ((a, names[0]), (b, names[1])):
            await each.drop_database(name)


async def name_of_p1() -> str:
    player = await Player.get(P1)
    assert player is not None
    return player.name


async def test_explicit_wins_over_a_scope_and_a_scope_over_the_default(
    clients: tuple[bsonic.Client, bsonic.Client],
) -> None:
    a, b = clients
    bsonic.set_default_client(b)
    assert bsonic.current_client() is b
    assert await name_of_p1() == "B"
    with bsonic.use(a) as scoped:
        assert scoped is a
        assert bsonic.current_client() is a
        assert await name_of_p1() == "A"
        found = await Player.get(b, P1)
        assert found is not None
        assert found.name == "B", "a client passed explicitly wins over the scope"
        assert [p.name for p in await Player.find(b, Player.id == P1).all()] == ["B"]
        assert [p.name for p in await Player.find(Player.id == P1).all()] == ["A"]
        assert [p.name for p in await Player.find().all()] == ["A"]
        assert [d["name"] for d in await Player.aggregate(b).all()] == ["B"]
        assert [d["name"] for d in await Player.aggregate().all()] == ["A"]
        raw = bsonic.raw_pipeline([{"$match": {"name": "A"}}])
        assert len(await Player.aggregate(raw).all()) == 1
        assert len(await Player.aggregate(pipeline=raw).all()) == 1
        assert await Player.aggregate(b, raw).all() == []
        assert await Player.aggregate(b, pipeline=raw).all() == []
    assert bsonic.current_client() is b
    assert await name_of_p1() == "B"


async def test_a_session_passed_explicitly_wins(clients: tuple[bsonic.Client, bsonic.Client]) -> None:
    a, b = clients
    async with b.start_session() as session:
        with bsonic.use(a):
            found = await Player.get(session, P1)
            assert found is not None
            assert found.name == "B"
            assert [p.name for p in await Player.find(session).all()] == ["B"]
            created = await Player.create(session, name="Cy")
            await Player(name="Di").create(session)
    assert await b.model(Player).get(created.id) is not None
    assert await a.model(Player).get(created.id) is None


async def test_create_without_a_client(clients: tuple[bsonic.Client, bsonic.Client]) -> None:
    a, b = clients
    with bsonic.use(a):
        created = await Player.create(name="Cy")
        assert_type(created, Player)
        assert created.is_loaded
        built = Player(name="Di")
        assert await built.create() is built
        explicit = await Player.create(b, name="Ed")
        member = await Member.create(handle="ada")
        assert_type(member, Member)
        assert await Member(handle="bo").create(b) is not None
    assert {p.name for p in await a.model(Player).find().all()} == {"A", "Cy", "Di"}
    assert {p.name for p in await b.model(Player).find().all()} == {"B", "Ed"}
    assert explicit.is_loaded
    assert await a.model(Member).get(member.id) == member
    assert [m.handle for m in await b.model(Member).find().all()] == ["bo"]


async def test_scopes_nest_and_reset(clients: tuple[bsonic.Client, bsonic.Client]) -> None:
    a, b = clients
    with bsonic.use(a):
        with bsonic.use(b):
            assert await name_of_p1() == "B"
            with bsonic.use(a):
                assert await name_of_p1() == "A"
            assert await name_of_p1() == "B"
        assert await name_of_p1() == "A"
    with pytest.raises(RuntimeError, match="no client is set"):
        bsonic.current_client()

    scope = bsonic.use(a)
    with scope, pytest.raises(RuntimeError, match="scope is active already"):
        scope.__enter__()
    with scope:  # once exited, a scope can be entered again
        assert bsonic.current_client() is a


async def test_a_scope_resets_when_its_block_raises(client: bsonic.Client) -> None:
    with pytest.raises(ValueError, match="boom"), bsonic.use(client):
        raise ValueError("boom")
    with pytest.raises(RuntimeError, match="no client is set"):
        bsonic.current_client()


async def test_concurrent_tasks_do_not_see_each_others_scopes(clients: tuple[bsonic.Client, bsonic.Client]) -> None:
    a, b = clients
    entered = asyncio.Barrier(2)

    async def read_through(client: bsonic.Client) -> list[str]:
        names = []
        with bsonic.use(client):
            await entered.wait()  # both scopes are active now
            for _ in range(3):
                names.append(await name_of_p1())
                await asyncio.sleep(0)
        return names

    assert await asyncio.gather(read_through(a), read_through(b)) == [["A"] * 3, ["B"] * 3]


async def test_a_task_created_in_a_scope_keeps_it(clients: tuple[bsonic.Client, bsonic.Client]) -> None:
    a, b = clients
    started = asyncio.Event()
    go_on = asyncio.Event()

    async def later() -> str:
        started.set()
        await go_on.wait()
        return await name_of_p1()

    with bsonic.use(a):
        task = asyncio.create_task(later())  # asyncio copies the context into the task
        await started.wait()
    bsonic.set_default_client(b)
    go_on.set()
    assert await task == "A", "the task keeps the scope it was created in, after the block ended"
    assert await name_of_p1() == "B"


async def test_threads_see_a_scope_only_in_a_copied_context(client: bsonic.Client) -> None:
    def current() -> bsonic.Client | None:
        try:
            return bsonic.current_client()
        except RuntimeError:
            return None

    def in_thread(target: Callable[[], bsonic.Client | None]) -> bsonic.Client | None:
        found: list[bsonic.Client | None] = []
        thread = threading.Thread(target=lambda: found.append(target()))
        thread.start()
        thread.join()
        return found[0]

    # Free-threaded builds of Python 3.14+ start threads in a copy of the caller's context.
    inherits = inherits_context()
    with bsonic.use(client):
        assert in_thread(current) is (client if inherits else None)
        context = contextvars.copy_context()
        assert in_thread(lambda: context.run(current)) is client
        assert await asyncio.to_thread(current) is client, "asyncio.to_thread copies the context"

    other = bsonic.testing.memory_client()
    bsonic.set_default_client(other)
    assert in_thread(current) is other, "the process-wide default reaches every thread"
    with bsonic.use(client):
        assert in_thread(current) is (client if inherits else other)
        assert await asyncio.to_thread(current) is client


async def test_a_thread_reads_through_the_scope_of_a_copied_context(
    clients: tuple[bsonic.Client, bsonic.Client],
) -> None:
    a, b = clients
    bsonic.set_default_client(b)

    def read_in_a_loop_of_its_own() -> str:
        return asyncio.run(name_of_p1())

    with bsonic.use(a):
        assert await asyncio.to_thread(read_in_a_loop_of_its_own) == "A"
    assert await asyncio.to_thread(read_in_a_loop_of_its_own) == "B"


def test_threads_use_scopes_of_their_own() -> None:
    clients = [bsonic.testing.memory_client() for _ in range(8)]
    barrier = threading.Barrier(len(clients))
    seen: list[bool] = []

    def run(client: bsonic.Client) -> None:
        with bsonic.use(client):
            barrier.wait()
            seen.append(all(bsonic.current_client() is client for _ in range(1000)))

    threads = [threading.Thread(target=run, args=(client,)) for client in clients]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert seen == [True] * len(clients)


def test_threads_see_the_default_as_it_is_set_and_cleared() -> None:
    # The process-wide default is one reference: threads that set and clear it while others read
    # it see a client or None, never anything else (free-threaded builds included).
    clients = [bsonic.testing.memory_client() for _ in range(4)]
    stop = threading.Event()
    wrong: list[object] = []

    def write(client: bsonic.Client) -> None:
        while not stop.is_set():
            bsonic.set_default_client(client)
            bsonic.set_default_client(None)

    def read() -> None:
        while not stop.is_set():
            try:
                found = bsonic.current_client()
            except RuntimeError:
                continue
            if found not in clients:
                wrong.append(found)

    threads = [threading.Thread(target=write, args=(client,)) for client in clients]
    threads += [threading.Thread(target=read) for _ in range(4)]
    for thread in threads:
        thread.start()
    threading.Event().wait(0.2)
    stop.set()
    for thread in threads:
        thread.join()
    assert wrong == []


async def test_get_or_raise_on_the_class(clients: tuple[bsonic.Client, bsonic.Client]) -> None:
    a, b = clients
    with bsonic.use(a):
        found = await Player.get_or_raise(P1)
        assert_type(found, Player)
        assert found.name == "A"
        assert (await Player.get_or_raise(b, P1)).name == "B", "a client passed explicitly wins over the scope"
        missing = ObjectId()
        with pytest.raises(bsonic.DocumentNotFoundError) as raised:
            await Player.get_or_raise(missing)
        assert raised.value.id == missing
        member = await Member.create(handle="ada")
        assert_type(await Member.get_or_raise(member.id), Member)
        assert await Member.get_or_raise(a, member.id) == member
        async with b.start_session() as session:
            assert (await Player.get_or_raise(session, P1)).name == "B"


async def test_delete_on_the_class_names_the_calls_that_delete(models: bsonic.Client) -> None:
    deleted: list[str] = []
    remove = models.hook("after_delete", Player, lambda player, context: deleted.append(player.name))
    try:
        ada = await Player.create(models, name="Ada")
        member = await Member.create(models, handle="ada")
        refusal = (
            r"^Player\.delete\(\) deletes an instance, and the class has no delete by id: "
            r"`await client\.model\(Player\)\.delete\(id\)` deletes the document with the id \(no hooks run\), "
            r"`await instance\.delete\(\)` an instance that was read \(its hooks run\)$"
        )
        with bsonic.collect() as usage:
            for call in (
                lambda: Player.delete(models, ada.id),  # type: ignore[call-overload]
                lambda: Player.delete(ada.id),
                lambda: Player.delete(),  # type: ignore[call-overload]
            ):
                with pytest.raises(TypeError, match=refusal):
                    await call()
            with pytest.raises(TypeError, match=r"^Member\.delete\(\) deletes an instance"):
                await Member.delete(models, member.id)  # type: ignore[call-overload]
            with pytest.raises(
                TypeError, match=r"Player\.delete\(\) of an instance deletes that instance and takes no id"
            ):
                await ada.delete(ada.id)  # type: ignore[call-overload]
        assert usage.calls == 0
        assert await Player.delete(ada) == ada, "the instance method called through the class deletes it"
        assert deleted == ["Ada"]
    finally:
        remove()


class Archived(bsonic.Model, collection="archived_players"):
    """A soft delete: its own delete() marks the document, and hard=True deletes it through super()."""

    name: Attr[str]
    archived: Attr[bool] = field(default=False)

    @override
    async def delete(
        self, client: bsonic.Client | bsonic.Session | None = None, /, *, hard: bool = False, **options: Any
    ) -> Any:
        if hard:
            return await super().delete(client, **options)
        self.archived = True
        return await self.save(client)


async def test_a_model_overrides_delete_and_reaches_the_instance_method_through_super(models: bsonic.Client) -> None:
    deleted: list[str] = []
    remove = models.hook("after_delete", Archived, lambda archived, context: deleted.append(archived.name))
    try:
        ada = await Archived.create(models, name="Ada")
        await ada.delete()  # its own delete(): a soft one
        stored = await Archived.get_or_raise(models, ada.id)
        assert stored.archived
        assert await stored.delete(hard=True, returning=False) is True  # super().delete(**options)
        assert await Archived.get(models, ada.id) is None
        bo = await Archived.create(models, name="Bo")
        assert await bsonic.Model.delete(bo) == bo  # the base's method, called through its class
        assert await Archived.get(models, bo.id) is None
        assert deleted == ["Ada", "Bo"], "the instance method ran the hooks"
    finally:
        remove()


async def test_calls_without_a_client_fail_before_any_io(client: bsonic.Client) -> None:
    hint = r"or set one with `with bsonic\.use\(client\):` or `bsonic\.set_default_client\(client\)`"
    with bsonic.collect() as usage:
        with pytest.raises(TypeError, match=r"^Player\.get\(\) needs a client: pass one \(`await Player\.get\(client"):
            await Player.get(P1)
        with pytest.raises(TypeError, match=r"^Player\.get\(\) needs a client"):
            await Player.get(None)  # an id, never a client: no client is set
        with pytest.raises(TypeError, match=r"Player\.find\(\) needs a client: .*" + hint):
            Player.find(Player.score > 3)
        with pytest.raises(TypeError, match=r"Player\.find\(\) needs a client: .*" + hint):
            Player.find()
        with pytest.raises(TypeError, match=r"Player\.aggregate\(\) needs a client: .*" + hint):
            Player.aggregate()
        with pytest.raises(TypeError, match=r"Player\.create\(\) needs a client: .*" + hint):
            await Player.create(name="Ada")
        with pytest.raises(TypeError, match=r"Player\.create\(\) needs a client: pass one \(`await instance\.create"):
            await Player(name="Ada").create()
        with pytest.raises(TypeError, match=r"Member\.get\(\) needs a client"):
            await Member.get(P1)
        with pytest.raises(
            TypeError, match=r"^Player\.get_or_raise\(\) needs a client: pass one \(`await Player\.get_or"
        ):
            await Player.get_or_raise(P1)
        with pytest.raises(TypeError, match=r"^Member\.get_or_raise\(\) needs a client: .*" + hint):
            await Member.get_or_raise(P1)
        with pytest.raises(TypeError, match=r"Member\.create\(\) needs a client"):
            await Member.create(handle="ada")
        for method in ("save", "delete", "refresh"):
            with pytest.raises(RuntimeError, match=rf"Player\.{method}\(\): .*no client is set.*" + hint):
                await getattr(Player(name="Ada"), method)()
        with pytest.raises(RuntimeError, match=r"Player\.increment\(\): .*no client is set"):
            await Player(name="Ada").increment(Player.score)
        with pytest.raises(RuntimeError, match=r"Member\.save\(\): .*no client is set"):
            await Member(handle="ada").save()
    assert usage.calls == 0


async def refuse_wrong_first_arguments(client: bsonic.Client) -> None:
    first = r"\(\) takes a bsonic\.Client \(or a bsonic\.Session\) first, got "
    with pytest.raises(TypeError, match=r"Player\.create" + first + "str"):
        await Player.create("p1", name="Ada")  # type: ignore[call-overload]
    with pytest.raises(TypeError, match=r"Player\.create" + first + "NoneType"):
        await Player.create(None, name="Ada")  # type: ignore[call-overload]
    with pytest.raises(TypeError, match=r"Player\.create" + first + "NoneType"):
        await Player(name="Ada").create(None)  # type: ignore[call-overload]
    with pytest.raises(TypeError, match=r"Player\.find" + first + "NoneType"):
        Player.find(None)  # type: ignore[call-overload]
    with pytest.raises(TypeError, match=r"Player\.find" + first + "str"):
        Player.find("score > 3")  # type: ignore[call-overload]
    with pytest.raises(TypeError, match=r"Player\.aggregate" + first + "NoneType"):
        Player.aggregate(None)  # type: ignore[call-overload]
    with pytest.raises(TypeError, match=r"Player\.get" + first + "str"):
        await Player.get("client", P1)  # type: ignore[call-overload]
    with pytest.raises(TypeError, match=r"Player\.get\(\) takes an id, after the client"):
        await Player.get(client)
    with pytest.raises(TypeError, match=r"Player\.get\(\) takes an id, after the client"):
        await Player.get()  # type: ignore[call-overload]
    with pytest.raises(TypeError, match=r"Player\.get_or_raise" + first + "str"):
        await Player.get_or_raise("client", P1)  # type: ignore[call-overload]
    with pytest.raises(TypeError, match=r"Player\.get_or_raise\(\) takes an id, after the client"):
        await Player.get_or_raise(client)


async def test_wrong_first_arguments_are_refused_whatever_the_current_client(client: bsonic.Client) -> None:
    with bsonic.collect() as usage:
        await refuse_wrong_first_arguments(client)  # no client is set
        with bsonic.use(client):
            await refuse_wrong_first_arguments(client)  # None is never "no client"
        bsonic.set_default_client(client)
        await refuse_wrong_first_arguments(client)
    assert usage.calls == 0


async def test_instances_stay_bound_to_the_client_that_read_them(clients: tuple[bsonic.Client, bsonic.Client]) -> None:
    a, b = clients
    with bsonic.use(a):
        player = await Player.get(P1)
        created = await Player.create(name="Cy")
        member = await Member.create(handle="ada")
    assert player is not None
    bsonic.set_default_client(b)
    with bsonic.use(b):
        player.name = "A2"
        await player.save()  # through a, which read it
        await created.increment(Player.score)
        await member.increment(bsonic.attr(Member.visits))
    assert (await a.model(Player).get_or_raise(P1)).name == "A2"
    assert (await a.model(Player).get_or_raise(created.id)).score == 1
    assert (await a.model(Member).get_or_raise(member.id)).visits == 1
    assert (await b.model(Player).get_or_raise(P1)).name == "B"
    assert await b.model(Player).get(created.id) is None


async def test_unbound_instances_use_the_current_client(clients: tuple[bsonic.Client, bsonic.Client]) -> None:
    a, b = clients
    with bsonic.use(a):
        new = Player(name="Cy")
        assert await new.save() is new  # as a.model(Player).save(new): creates it, and binds it
        assert new.is_loaded
    await new.increment(Player.score)  # bound to a now, outside the scope too
    assert (await a.model(Player).get_or_raise(new.id)).score == 1

    bsonic.set_default_client(b)
    stale = Player(id=P1, name="ignored")
    await stale.refresh()  # as b.model(Player).refresh(stale): by id
    assert stale.name == "B"
    assert stale.is_loaded

    # from_document(), copy() and unpickled instances are unbound too.
    decoded = Player.from_document({"_id": P1, "name": "B"})
    await decoded.update(Player.score.increment(5))  # as b.model(Player).update(decoded, ...)
    assert decoded.score == 5
    copied = (await a.model(Player).get_or_raise(new.id)).copy(id=ObjectId(), name="Copy")
    await copied.create()
    assert await b.model(Player).get(copied.id) is not None
    unpickled = pickle.loads(pickle.dumps(await a.model(Player).get_or_raise(new.id)))
    with pytest.raises(bsonic.DocumentNotFoundError):
        await unpickled.add(Player.score, 2)  # through b, where no such document is
    assert await b.model(Player).get(new.id) is None
    assert (await a.model(Player).get_or_raise(new.id)).score == 1

    unbound = Player(id=P1, name="B")
    deleted = await unbound.delete()  # as b.model(Player).delete(unbound): by id
    assert deleted is not None
    assert (deleted.name, deleted.score) == ("B", 5)
    assert await b.model(Player).get(P1) is None
    assert await a.model(Player).get(P1) is not None

    member = Member(handle="cy")
    await member.save()
    assert await b.model(Member).get(member.id) == member
    with bsonic.use(a):
        await member.increment(bsonic.attr(Member.visits))  # bound to b, which wrote it
    assert (await b.model(Member).get_or_raise(member.id)).visits == 1
    revived = pickle.loads(pickle.dumps(member))
    with bsonic.use(a), pytest.raises(bsonic.DocumentNotFoundError):
        await revived.refresh()  # unbound: through a, where no such document is


async def test_clearing_the_default(client: bsonic.Client) -> None:
    bsonic.set_default_client(client)
    assert bsonic.current_client() is client
    bsonic.set_default_client(None)
    with pytest.raises(RuntimeError, match=r"bsonic\.current_client\(\): no client is set"):
        bsonic.current_client()
    with pytest.raises(TypeError, match="needs a client"):
        await Player.get(P1)


def test_use_and_set_default_client_take_only_clients(client: bsonic.Client) -> None:
    with pytest.raises(TypeError, match=r"bsonic\.use\(\) takes a bsonic\.Client, got str"):
        bsonic.use("client")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match=r"bsonic\.use\(\) takes a bsonic\.Client, got NoneType"):
        bsonic.use(None)  # type: ignore[arg-type]
    session = client.start_session()
    with pytest.raises(TypeError, match=r"bsonic\.use\(\) takes a bsonic\.Client, got Session: .*each call"):
        bsonic.use(session)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match=r"set_default_client\(\) takes a bsonic\.Client or None, got str"):
        bsonic.set_default_client("client")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match=r"set_default_client\(\) takes a bsonic\.Client or None, got Session"):
        bsonic.set_default_client(session)  # type: ignore[arg-type]
    assert repr(bsonic.use(client)) == f"bsonic.use({client!r})"


async def test_current_client_reaches_what_is_not_a_model_call(models: bsonic.Client, topology: str) -> None:
    with bsonic.use(models):
        async with bsonic.current_client().batch_writer() as batch:
            batch.create(Player(name="Batched"))
        assert [p.name for p in await Player.find(Player.name == "Batched").all()] == ["Batched"]
        if topology != "standalone":  # transactions need a replica set or a sharded cluster
            await Player.create(name="Ready")  # the collection exists before the transaction
            async with bsonic.current_client().transaction() as tx:
                tx.create(Player(name="InTx"))
            assert await Player.find(Player.name == "InTx").count() == 1


async def test_a_closed_default_client_raises_shutdown_error(connect: Connect) -> None:
    closed = connect(default_database="bsonic_closed")
    await closed.close()
    with bsonic.use(closed), pytest.raises(bsonic.ShutdownError):
        await Player.get(P1)
