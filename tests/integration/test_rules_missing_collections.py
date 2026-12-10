"""Delete rules that reach a model whose collection does not exist yet (issue 440, ADR 0059).

On a sharded cluster a transaction that touches a collection that does not exist yet is aborted
(``TransientTransactionError``, 13388: its shards do not know the collection's sharding status),
once for each such collection, and bsonic's transaction planned and ran the hooks again each time.
A rule whose collection does not exist reaches no document, so a delete skips it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

import pytest

import bsonic
from bsonic import Attr, Ref, field

#: What the hooks of the tests' models did, in order (cleared before each test).
LOG: list[str] = []


class Board(bsonic.Model, collection="mc_boards"):
    name: Attr[str] = field(default="")


class Card(bsonic.Model, collection="mc_cards"):
    """Its collection exists: a cascade with hooks."""

    board: Attr[Ref[Board]] = field(on_delete="cascade", hooks=True, index=True)

    @bsonic.before_delete
    def deleting(self) -> None:
        LOG.append("before_delete card")


class Sticker(bsonic.Model, collection="mc_stickers"):
    """Its collection is never created, nor are those below (no write, no ``ensure_indexes()``)."""

    board: Attr[Ref[Board]] = field(on_delete="cascade", index=True)


class Badge(bsonic.Model, collection="mc_badges"):
    board: Attr[Ref[Board] | None] = field(default=None, on_delete="nullify", index=True)


class Hooked(bsonic.Model, collection="mc_hooked"):
    board: Attr[Ref[Board]] = field(on_delete="cascade", hooks=True, index=True)

    @bsonic.before_delete
    def deleting(self) -> None:
        LOG.append("before_delete hooked")


class Nulled(bsonic.Model, collection="mc_nulled"):
    board: Attr[Ref[Board] | None] = field(default=None, on_delete="nullify", hooks=True, index=True)

    @bsonic.before_update
    def changing(self) -> None:
        LOG.append("before_update nulled")


class Shelf(bsonic.Model, collection="mc_shelves"):
    boards: Attr[list[Ref[Board]]] = field(default_factory=list, on_delete="pull", index=True)


class Denied(bsonic.Model, collection="mc_denied"):
    board: Attr[Ref[Board] | None] = field(default=None, on_delete="deny", index=True)


MISSING = (Sticker, Badge, Hooked, Nulled, Shelf, Denied)


@pytest.fixture(autouse=True)
def log() -> Iterator[list[str]]:
    LOG.clear()
    yield LOG
    LOG.clear()


@pytest.fixture
def replicated(topology: str) -> None:
    if topology == "standalone":
        pytest.skip("delete rules run in a transaction, which needs a replica set or a sharded cluster")


@pytest.fixture
async def ready(models: bsonic.Client, replicated: None) -> bsonic.Client:
    """The collections of Board and Card exist, those of the other models do not."""
    for model in (Board, Card):
        collection = models.model(model).collection
        await collection.database.command({"create": collection.name})
    await models.ensure_indexes(Board, Card)
    return models


async def exists(client: bsonic.Client, model: type) -> bool:
    collection = client.model(model).collection
    return collection.name in await collection.database.list_collection_names()


async def delete_the_board(client: bsonic.Client, how: str, board: Board) -> None:
    if how == "instance":
        assert await board.delete() is not None
    elif how == "delete_many":
        assert await client.model(Board).delete_many(Board.name == board.name) == 1
    elif how == "find().delete()":
        assert await client.model(Board).find(Board.name == board.name).delete() == 1
    elif how == "find_one_and_delete":
        assert await client.model(Board).find_one_and_delete(Board.name == board.name) is not None
    elif how == "client.transaction()":
        async with client.transaction() as tx:
            tx.delete(board)
    elif how == "tx.delete_many":
        async with client.transaction() as tx:
            tx.delete_many(Board.name == board.name)
    elif how == "atomic=False":
        assert await client.model(Board).delete(board, atomic=False) is not None
    else:
        raise AssertionError(how)


HOW = [
    "instance",
    "delete_many",
    "find().delete()",
    "find_one_and_delete",
    "client.transaction()",
    "tx.delete_many",
    "atomic=False",
]


@pytest.mark.parametrize("how", HOW)
async def test_a_delete_whose_rules_reach_missing_collections_runs_its_hooks_once(
    ready: bsonic.Client, log: list[str], how: str
) -> None:
    board = await ready.model(Board).create(Board(name="b"))
    await ready.model(Card).create(Card(board=Ref(board)))
    log.clear()
    await delete_the_board(ready, how, board)
    assert log == ["before_delete card"]  # not once for each collection that does not exist
    assert await ready.model(Card).find().count() == 0
    assert await ready.model(Board).find().count() == 0
    for model in MISSING:  # the delete did not create them
        assert not await exists(ready, model)


async def test_a_delete_in_the_applications_transaction_applies_the_rules_of_missing_collections(
    ready: bsonic.Client, log: list[str]
) -> None:
    # (Nothing is skipped there: the transaction may have sent nothing yet, and MongoDB aborts and
    # runs the application's function again where it must.)
    board = await ready.model(Board).create(Board(name="b"))
    await ready.model(Card).create(Card(board=Ref(board)))

    async def work(session: bsonic.Session) -> None:
        await session.model(Board).delete(board.id)

    await ready.run_transaction(work)
    assert await ready.model(Board).find().count() == 0
    assert await ready.model(Card).find().count() == 0


@pytest.mark.parametrize(
    ("holder", "make"),
    [
        (Sticker, lambda board: Sticker(board=Ref(board))),
        (Badge, lambda board: Badge(board=Ref(board))),
        (Hooked, lambda board: Hooked(board=Ref(board))),
        (Nulled, lambda board: Nulled(board=Ref(board))),
        (Shelf, lambda board: Shelf(boards=[Ref(board)])),
    ],
)
async def test_a_rule_applies_once_its_collection_exists(
    ready: bsonic.Client, holder: type, make: Callable[[Board], Any]
) -> None:
    # What a delete found absent is asked again by the next one: another process may create it.
    first = await ready.model(Board).create(Board(name="first"))
    await first.delete()
    assert not await exists(ready, holder)
    board = await ready.model(Board).create(Board(name="b"))
    created = await ready.model(holder).create(make(board))
    assert await exists(ready, holder)
    await board.delete()
    document = await ready.model(holder).get(created.id)
    if holder in (Sticker, Hooked):
        assert document is None  # cascaded
    elif holder is Shelf:
        assert document is not None
        assert document.boards == []  # pulled
    else:
        assert document is not None
        assert document.board is None  # nullified


async def test_a_deny_rule_of_a_collection_that_exists_still_refuses_the_delete(ready: bsonic.Client) -> None:
    board = await ready.model(Board).create(Board(name="b"))
    await ready.model(Denied).create(Denied(board=Ref(board)))
    with pytest.raises(bsonic.ReferencedError):
        await board.delete()
    assert await ready.model(Board).find().count() == 1


async def test_what_a_delete_asks_of_the_collections_it_reaches_is_asked_once(ready: bsonic.Client) -> None:
    for model in MISSING:  # (all of them exist: nothing is skipped, nothing is asked again)
        collection = ready.model(model).collection
        await collection.database.command({"create": collection.name})
    await ready.model(Denied).find().count()
    first = await ready.model(Board).create(Board(name="first"))
    with bsonic.collect() as seen:
        await first.delete()
    asked = [record for record in seen.records if record.command == "listCollections"]
    assert len(asked) == 1  # one for the database, in the transaction after its first command
    commands = [record.command for record in seen.records]
    assert commands[0] == "findAndModify"
    assert commands.index("listCollections") > 0

    second = await ready.model(Board).create(Board(name="second"))
    with bsonic.collect() as seen:
        await second.delete()
    assert [record for record in seen.records if record.command == "listCollections"] == []


async def test_a_delete_applies_its_rules_when_the_collections_cannot_be_listed(
    ready: bsonic.Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A user that may not list collections gets what it had: the rules are sent as before.
    from bsonic.database import Database

    command = Database.command

    async def refusing(self: Database, document: Any, *args: Any, **kwargs: Any) -> Any:
        if "listCollections" in document:
            raise bsonic.CommandError("not authorized on the database to execute listCollections")
        return await command(self, document, *args, **kwargs)

    monkeypatch.setattr(Database, "command", refusing)
    board = await ready.model(Board).create(Board(name="b"))
    card = await ready.model(Card).create(Card(board=Ref(board)))
    await board.delete()
    assert await ready.model(Card).get(card.id) is None


@pytest.mark.parametrize("holder", [Sticker, Badge, Hooked, Nulled, Shelf])
async def test_a_transaction_applies_the_rules_of_a_collection_its_own_writes_create(
    ready: bsonic.Client, log: list[str], holder: type
) -> None:
    # A collection that an earlier write of the transaction creates is not listed outside it until
    # the commit: its rules apply all the same.
    board = await ready.model(Board).create(Board(name="b"))
    made = {
        Sticker: lambda: Sticker(board=Ref(board)),
        Badge: lambda: Badge(board=Ref(board)),
        Hooked: lambda: Hooked(board=Ref(board)),
        Nulled: lambda: Nulled(board=Ref(board)),
        Shelf: lambda: Shelf(boards=[Ref(board)]),
    }[holder]()
    async with ready.transaction() as tx:
        tx.create(made)
        tx.delete(board)
    document = await ready.model(holder).get(made.id)
    if holder in (Sticker, Hooked):
        assert document is None  # cascaded
    elif holder is Shelf:
        assert document is not None
        assert document.boards == []  # pulled
    else:
        assert document is not None
        assert document.board is None  # nullified
    assert log == {Hooked: ["before_delete hooked"], Nulled: ["before_update nulled"]}.get(holder, [])


async def test_a_transaction_refuses_a_delete_that_a_deny_rule_of_a_collection_it_creates_refuses(
    ready: bsonic.Client,
) -> None:
    board = await ready.model(Board).create(Board(name="b"))

    async def delete() -> None:
        async with ready.transaction() as tx:
            tx.create(Denied(board=Ref(board)))
            tx.delete_many(Board.name == "b")

    with pytest.raises(bsonic.TransactionCanceledError):
        await delete()
    assert await ready.model(Board).find().count() == 1
    assert not await exists(ready, Denied)
