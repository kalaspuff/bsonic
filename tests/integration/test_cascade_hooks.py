"""Delete rules that run the hooks of the documents they reach (``field(on_delete=..., hooks=True)``, ADR 0059)."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Annotated, Any

import pytest

import bsonic
from bsonic import Attr, Ref, field
from bsonic._delete_rules import Applying
from bsonic.testing import capture_events

#: What the hooks of the tests' models did, in order (cleared before each test).
LOG: list[str] = []


class Board(bsonic.Model, collection="ch_boards"):
    name: Attr[str] = field(default="")

    @bsonic.after_delete
    def deleted(self) -> None:
        LOG.append(f"after_delete board {self.name}")


class Card(bsonic.Model, collection="ch_cards"):
    board: Attr[Ref[Board]] = field(on_delete="cascade", hooks=True, index=True)
    title: Attr[str] = field(default="")

    @bsonic.before_delete
    def deleting(self) -> None:
        LOG.append(f"before_delete card {self.title}")
        if self.title == "locked":
            raise PermissionError(f"the card {self.title} is locked")

    @bsonic.after_delete
    def deleted(self) -> None:
        LOG.append(f"after_delete card {self.title}")
        if self.title == "loud":
            raise RuntimeError("a loud card")


class Comment(bsonic.Model, collection="ch_comments"):
    """A level below the cards."""

    card: Attr[Ref[Card]] = field(on_delete="cascade", hooks=True, index=True)
    text: Attr[str] = field(default="")

    @bsonic.before_delete
    def deleting(self) -> None:
        LOG.append(f"before_delete comment {self.text}")

    @bsonic.after_delete
    def deleted(self) -> None:
        LOG.append(f"after_delete comment {self.text}")


class Pin(bsonic.Model, collection="ch_pins"):
    board: Attr[Ref[Board] | None] = field(default=None, on_delete="nullify", hooks=True, index=True)
    label: Attr[str] = field(default="")

    @bsonic.before_update
    def changing(self) -> None:
        LOG.append(f"before_update pin {self.label} board={self.board is not None}")

    @bsonic.after_update
    def changed(self) -> None:
        LOG.append(f"after_update pin {self.label} board={self.board is not None}")


class Shelf(bsonic.Model, collection="ch_shelves"):
    boards: Attr[list[Ref[Board]]] = field(default_factory=list, on_delete="pull", hooks=True, index=True)
    label: Attr[str] = field(default="")

    @bsonic.before_update
    def changing(self) -> None:
        LOG.append(f"before_update shelf {self.label} boards={len(self.boards)}")

    @bsonic.after_update
    def changed(self) -> None:
        LOG.append(f"after_update shelf {self.label} boards={len(self.boards)}")


class Sticker(bsonic.Model, collection="ch_stickers"):
    """A cascade without ``hooks=True``: its documents' hooks never run."""

    board: Attr[Ref[Board]] = field(on_delete="cascade", index=True)

    @bsonic.before_delete
    def deleting(self) -> None:
        LOG.append("before_delete sticker")


class Sheet(bsonic.Model, collection="ch_sheets"):
    """A cascade with hooks to documents that own files."""

    board: Attr[Ref[Board]] = field(on_delete="cascade", hooks=True, index=True)
    file_id: Attr[bsonic.ObjectId] = field(owns_files="ch_sheets")

    @bsonic.after_delete
    def deleted(self) -> None:
        LOG.append("after_delete sheet")


class Badge(bsonic.PydanticModel, collection="ch_badges"):
    board: Annotated[Ref[Board], bsonic.OnDelete("cascade", hooks=True), bsonic.Indexed()]

    @bsonic.before_delete
    def deleting(self) -> None:
        LOG.append("before_delete badge")


class Marker(bsonic.Model, collection="ch_markers"):
    """Two rules with hooks that change the same document."""

    first: Attr[Ref[Board] | None] = field(default=None, on_delete="nullify", hooks=True, index=True)
    second: Attr[Ref[Board] | None] = field(default=None, on_delete="nullify", hooks=True, index=True)

    @bsonic.before_update
    def changing(self) -> None:
        LOG.append(f"before_update marker first={self.first is not None} second={self.second is not None}")

    @bsonic.after_update
    def changed(self) -> None:
        LOG.append(f"after_update marker first={self.first is not None} second={self.second is not None}")


class Clip(bsonic.Model, collection="ch_clips"):
    """A cascade without hooks declared before one with them, to the same board."""

    plain: Attr[Ref[Board] | None] = field(default=None, on_delete="cascade", index=True)
    hooked: Attr[Ref[Board] | None] = field(default=None, on_delete="cascade", hooks=True, index=True)

    @bsonic.before_delete
    def deleting(self) -> None:
        LOG.append("before_delete clip")

    @bsonic.after_delete
    def deleted(self) -> None:
        LOG.append("after_delete clip")


class Tag(bsonic.Model, collection="ch_tags", on_decode_error="skip"):
    """A model whose reads skip the documents that do not fit it."""

    board: Attr[Ref[Board]] = field(on_delete="cascade", hooks=True, index=True)
    label: Attr[str] = field(default="")


def _relabel(error: bsonic.DocumentDecodeError) -> Any:
    """Repairs a Note whose label is an int, and leaves out any other document."""
    if [(found.path, found.message) for found in error.errors] != [("label", "expected str, got BSON int")]:
        return None
    return Note(id=error.id, label="repaired")


class Note(bsonic.Model, collection="ch_notes", on_decode_error=_relabel):
    """A model whose reads repair the documents that do not fit it, by a function."""

    board: Attr[Ref[Board] | None] = field(default=None, on_delete="cascade", hooks=True, index=True)
    label: Attr[str] = field(default="")

    @bsonic.before_delete
    def deleting(self) -> None:
        LOG.append(f"before_delete note {self.label}")


MODELS = (Board, Card, Comment, Pin, Shelf, Sticker, Sheet, Badge, Marker, Clip, Tag, Note)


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
async def ready(models: bsonic.Client) -> bsonic.Client:
    """The models' client, with their collections and indexes created (before any transaction)."""
    for model in MODELS:
        collection = models.model(model).collection
        await collection.database.command({"create": collection.name})
    await models.ensure_indexes(*MODELS)
    await models.gridfs("ch_sheets").ensure_indexes()
    return models


@pytest.fixture
async def library(ready: bsonic.Client, replicated: None) -> bsonic.Client:
    return ready


async def board_with_cards(client: bsonic.Client, name: str = "b", *titles: str) -> Board:
    board = await client.model(Board).create(Board(name=name))
    for title in titles or ("one", "two"):
        card = await client.model(Card).create(Card(board=Ref(board), title=title))
        await client.model(Comment).create(Comment(card=Ref(card), text=f"on {title}"))
    return board


@pytest.mark.parametrize("atomic", [True, False])
async def test_a_cascade_with_hooks_runs_the_hooks_of_the_documents_it_deletes(
    ready: bsonic.Client, topology: str, atomic: bool, log: list[str]
) -> None:
    if atomic and topology == "standalone":
        pytest.skip("delete rules run in a transaction, which needs a replica set or a sharded cluster")
    board = await board_with_cards(ready)
    await ready.model(Sticker).create(Sticker(board=Ref(board)))
    log.clear()
    assert await board.delete(atomic=atomic) is not None
    # Every before_* hook ran before anything was deleted, level by level;
    # the after_* hooks once the delete applied, the deleted document's own first.
    assert sorted(log[:2]) == ["before_delete card one", "before_delete card two"]
    assert sorted(log[2:4]) == ["before_delete comment on one", "before_delete comment on two"]
    assert log[4] == "after_delete board b"
    assert sorted(log[5:7]) == ["after_delete card one", "after_delete card two"]
    assert sorted(log[7:]) == ["after_delete comment on one", "after_delete comment on two"]
    assert await ready.model(Card).find().count() == 0
    assert await ready.model(Comment).find().count() == 0
    assert await ready.model(Sticker).find().count() == 0  # cascaded, without its hooks


async def test_a_before_hook_that_raises_stops_the_delete(library: bsonic.Client, log: list[str]) -> None:
    board = await board_with_cards(library, "b", "one", "locked")
    with pytest.raises(PermissionError, match="locked"):
        await board.delete()
    assert await library.model(Board).find().count() == 1  # the transaction was aborted
    assert await library.model(Card).find().count() == 2
    assert await library.model(Comment).find().count() == 2
    assert not [entry for entry in log if entry.startswith("after_")]


async def test_a_before_hook_that_raises_stops_a_delete_without_a_transaction_before_it_writes(
    ready: bsonic.Client, log: list[str]
) -> None:
    board = await board_with_cards(ready, "b", "one", "locked")
    with pytest.raises(PermissionError, match="locked"):
        await board.delete(atomic=False)
    assert await ready.model(Board).find().count() == 1  # nothing was written
    assert await ready.model(Card).find().count() == 2


async def test_an_after_hook_that_raises_does_not_keep_the_others_from_running(
    library: bsonic.Client, log: list[str]
) -> None:
    board = await board_with_cards(library, "b", "loud", "quiet")
    with pytest.raises(RuntimeError, match="a loud card"):
        await board.delete()
    assert await library.model(Card).find().count() == 0  # applied
    assert "after_delete card quiet" in log
    assert sorted(entry for entry in log if entry.startswith("after_delete comment")) == [
        "after_delete comment on loud",
        "after_delete comment on quiet",
    ]


@pytest.mark.parametrize("atomic", [True, False])
async def test_nullify_and_pull_with_hooks_run_the_update_hooks(
    ready: bsonic.Client, topology: str, atomic: bool, log: list[str]
) -> None:
    if atomic and topology == "standalone":
        pytest.skip("delete rules run in a transaction, which needs a replica set or a sharded cluster")
    library = ready
    board = await library.model(Board).create(Board(name="b"))
    other = await library.model(Board).create(Board(name="other"))
    await library.model(Pin).create(Pin(board=Ref(board), label="p"))
    await library.model(Shelf).create(Shelf(boards=[Ref(board), Ref(other)], label="s"))
    log.clear()
    await board.delete(atomic=atomic)
    assert sorted(log) == [
        "after_delete board b",
        "after_update pin p board=False",  # as stored after the rule's update
        "after_update shelf s boards=1",
        "before_update pin p board=True",  # as stored before it
        "before_update shelf s boards=2",
    ]
    assert log.index("before_update pin p board=True") < log.index("after_delete board b")
    pin = await library.model(Pin).find().one()
    assert pin.board is None
    shelf = await library.model(Shelf).find().one()
    assert shelf.boards == [Ref(other)]


async def test_the_hooks_of_a_delete_by_filter_and_of_find_one_and_delete_run(
    library: bsonic.Client, log: list[str]
) -> None:
    await board_with_cards(library, "a", "one")
    await board_with_cards(library, "b", "two")
    log.clear()
    assert await library.model(Board).delete_many(Board.name == "a") == 1
    assert sorted(log) == [
        "after_delete card one",
        "after_delete comment on one",
        "before_delete card one",
        "before_delete comment on one",
    ]
    log.clear()
    assert await library.model(Board).find_one_and_delete(Board.name == "b") is not None
    assert sorted(log) == [
        "after_delete card two",
        "after_delete comment on two",
        "before_delete card two",
        "before_delete comment on two",
    ]


async def test_in_a_transaction_the_after_hooks_run_once_it_committed(library: bsonic.Client, log: list[str]) -> None:
    board = await board_with_cards(library, "b", "one")
    log.clear()
    async with library.transaction() as tx:
        tx.delete(board)
        assert log == []  # nothing is sent before the transaction runs
    assert log[:2] == ["before_delete card one", "before_delete comment on one"]
    assert sorted(log[2:]) == ["after_delete board b", "after_delete card one", "after_delete comment on one"]


async def test_in_a_transaction_a_before_hook_that_raises_aborts_it(library: bsonic.Client, log: list[str]) -> None:
    board = await board_with_cards(library, "b", "locked")
    with pytest.raises(PermissionError, match="locked"):
        async with library.transaction() as tx:
            tx.delete(board)
    assert await library.model(Board).find().count() == 1
    assert await library.model(Card).find().count() == 1


async def test_in_a_session_transaction_the_hooks_run_with_the_delete(library: bsonic.Client, log: list[str]) -> None:
    board = await board_with_cards(library, "b", "one")
    log.clear()

    async def work(session: bsonic.Session) -> None:
        await session.model(Board).delete(board.id)
        assert sorted(log) == [
            "after_delete card one",
            "after_delete comment on one",
            "before_delete card one",
            "before_delete comment on one",
        ]

    await library.run_transaction(work)
    assert await library.model(Card).find().count() == 0


async def test_without_hooks_skips_the_hooks_of_what_the_rules_reach_too(
    library: bsonic.Client, log: list[str]
) -> None:
    board = await board_with_cards(library, "b", "locked")
    await library.model(Board).without_hooks().delete(board.id)  # (its before_delete would raise)
    assert log == []
    assert await library.model(Card).find().count() == 0


async def test_without_rules_no_hook_of_what_they_reach_runs(library: bsonic.Client, log: list[str]) -> None:
    board = await board_with_cards(library, "b", "one")
    log.clear()
    await library.model(Board).delete(board.id, rules=False)
    assert log == []
    assert await library.model(Card).find().count() == 1


async def test_the_client_hooks_of_the_documents_a_rule_reaches_run(library: bsonic.Client, log: list[str]) -> None:
    board = await board_with_cards(library, "b", "one")
    log.clear()
    seen: list[tuple[str, str]] = []
    remove = library.hook("before_delete", Card, lambda card, context: seen.append((card.title, context.operation)))
    try:
        await board.delete()
    finally:
        remove()
    assert seen == [("one", "delete")]


@pytest.mark.parametrize("writer", [False, True], ids=["delete", "client_transaction"])
async def test_the_after_hooks_that_run_after_bsonics_commit_are_told_of_no_session(
    library: bsonic.Client, log: list[str], writer: bool
) -> None:
    board = await board_with_cards(library, "b", "one")
    pin = await library.model(Pin).create(Pin(board=Ref(board), label="p"))
    log.clear()
    seen: list[tuple[str, bool]] = []

    async def audit(instance: Any, context: bsonic.HookContext) -> None:
        # Writes in the operation's session when there is one, as HookContext.session says.
        where = context.session if context.session is not None else context.client
        seen.append((type(instance).__name__, context.session is None))
        await where.model(Board).find().count()

    removes = [library.hook(point, None, audit) for point in ("after_delete", "after_update")]
    try:  # the transaction bsonic opens has committed, and its session ended
        if writer:
            async with library.transaction() as tx:
                tx.delete(board)
        else:
            await board.delete()
    finally:
        for remove in removes:
            remove()
    assert sorted(seen) == [("Board", True), ("Card", True), ("Comment", True), ("Pin", True)]
    # A model's own after_* hooks write through the instance's repository: not the ended session's.
    assert (await library.model(Pin).get_or_raise(pin.id)).board is None


async def test_a_cascade_with_hooks_deletes_the_files_its_documents_own(library: bsonic.Client, log: list[str]) -> None:
    board = await library.model(Board).create(Board(name="b"))
    sheets = library.gridfs("ch_sheets")
    file_id = await sheets.upload("sheet.txt", b"text")
    await library.model(Sheet).create(Sheet(board=Ref(board), file_id=file_id))
    with capture_events(library, "gridfs.*") as events:
        await board.delete()
    assert "after_delete sheet" in log
    assert [file async for file in sheets.find()] == []
    assert not [event for event in events if event.kind == "gridfs.files_left"]


async def test_pydantic_models_run_the_hooks_of_their_rules(library: bsonic.Client, log: list[str]) -> None:
    board = await library.model(Board).create(Board(name="b"))
    await library.model(Badge).create(Badge(board=Ref(board)))
    log.clear()
    await board.delete()
    assert log == ["before_delete badge", "after_delete board b"]
    assert await library.model(Badge).find().count() == 0


@pytest.mark.parametrize("atomic", [True, False])
async def test_after_update_sees_the_document_as_every_rule_left_it(
    ready: bsonic.Client, topology: str, atomic: bool, log: list[str]
) -> None:
    if atomic and topology == "standalone":
        pytest.skip("delete rules run in a transaction, which needs a replica set or a sharded cluster")
    board = await ready.model(Board).create(Board(name="b"))
    await ready.model(Marker).create(Marker(first=Ref(board), second=Ref(board)))
    log.clear()
    await board.delete(atomic=atomic)
    assert log == [
        "before_update marker first=True second=True",  # once, though two rules change it
        "after_delete board b",
        "after_update marker first=False second=False",
    ]


@pytest.mark.parametrize("mode", ["atomic", "not atomic", "in a transaction of the application's"])
async def test_a_document_that_a_cascade_without_hooks_reaches_too_runs_its_hooks(
    ready: bsonic.Client, topology: str, mode: str, log: list[str]
) -> None:
    if mode != "not atomic" and topology == "standalone":
        pytest.skip("delete rules run in a transaction, which needs a replica set or a sharded cluster")
    board = await ready.model(Board).create(Board(name="b"))
    await ready.model(Clip).create(Clip(plain=Ref(board), hooked=Ref(board)))
    log.clear()
    if mode == "in a transaction of the application's":

        async def work(session: bsonic.Session) -> None:
            await session.model(Board).delete(board.id)

        await ready.run_transaction(work)
    else:
        await board.delete(atomic=mode == "atomic")
    assert [entry for entry in log if "clip" in entry] == ["before_delete clip", "after_delete clip"]
    assert await ready.model(Clip).find().count() == 0


# ---- without a transaction, a write between bsonic's read and its delete ----------------------


class Route(bsonic.Model, collection="ch_routes"):
    name: Attr[str] = field(default="")


class Stop(bsonic.Model, collection="ch_stops"):
    """A cascade without hooks: a stop moved to another route between the plan and the delete is kept."""

    route: Attr[Ref[Route]] = field(on_delete="cascade", index=True)
    name: Attr[str] = field(default="")


class Ticket(bsonic.Model, collection="ch_tickets"):
    stop: Attr[Ref[Stop] | None] = field(default=None, on_delete="nullify", hooks=True, index=True)
    label: Attr[str] = field(default="")

    @bsonic.after_update
    def changed(self) -> None:
        LOG.append(f"after_update ticket {self.label} stop={self.stop is not None}")


class Pass(bsonic.Model, collection="ch_passes"):
    stops: Attr[list[Ref[Stop]]] = field(default_factory=list, on_delete="pull", hooks=True, index=True)
    label: Attr[str] = field(default="")

    @bsonic.after_update
    def changed(self) -> None:
        LOG.append(f"after_update pass {self.label} stops={len(self.stops)}")


async def test_atomic_false_runs_after_update_only_on_the_documents_a_rule_changed(
    ready: bsonic.Client, monkeypatch: pytest.MonkeyPatch, log: list[str]
) -> None:
    routes, stops = ready.model(Route), ready.model(Stop)
    route, other = await routes.create(Route(name="r")), await routes.create(Route(name="o"))
    gone = await stops.create(Stop(route=Ref(route), name="gone"))
    moved = await stops.create(Stop(route=Ref(route), name="moved"))
    for stop in (gone, moved):
        await ready.model(Ticket).create(Ticket(stop=Ref(stop), label=stop.name))
        await ready.model(Pass).create(Pass(stops=[Ref(stop)], label=stop.name))
    check_denies = Applying.check_denies

    async def moving_a_stop(self: Applying) -> None:  # another writer, between the plan and the delete
        monkeypatch.setattr(Applying, "check_denies", check_denies)
        await stops.update(moved.id, Stop.route.set(Ref(other)))
        await check_denies(self)

    monkeypatch.setattr(Applying, "check_denies", moving_a_stop)
    log.clear()
    await route.delete(atomic=False)
    assert await stops.get(gone.id) is None
    assert await stops.get(moved.id) is not None  # kept: so are the references to it
    tickets = {ticket.label: ticket.stop for ticket in await ready.model(Ticket).find().all()}
    assert tickets == {"gone": None, "moved": Ref(moved)}
    # The rules changed the documents that referred to the stop deleted, and only their hooks ran.
    assert sorted(entry for entry in log if entry.startswith("after_update")) == [
        "after_update pass gone stops=0",
        "after_update ticket gone stop=False",
    ]


class Chore(bsonic.Model, collection="ch_chores"):
    """A cascade with hooks to documents of the same model."""

    parent: Attr[Ref[Chore] | None] = field(default=None, on_delete="cascade", hooks=True, index=True)
    name: Attr[str] = field(default="")
    status: Attr[str] = field(default="done")

    @bsonic.before_delete
    def deleting(self) -> None:
        LOG.append(f"before_delete chore {self.name}")

    @bsonic.after_delete
    def deleted(self) -> None:
        LOG.append(f"after_delete chore {self.name}")


async def test_atomic_false_runs_both_delete_hooks_of_a_named_document_kept_then_deleted_by_a_cascade(
    ready: bsonic.Client, monkeypatch: pytest.MonkeyPatch, log: list[str]
) -> None:
    chores = ready.model(Chore)
    parent = await chores.create(Chore(name="parent"))
    child = await chores.create(Chore(name="child", parent=Ref(parent)))
    check_denies = Applying.check_denies

    async def reopening_the_child(self: Applying) -> None:  # another writer, between the plan and the delete
        monkeypatch.setattr(Applying, "check_denies", check_denies)
        await chores.update(child.id, Chore.status.set("open"))
        await check_denies(self)

    monkeypatch.setattr(Applying, "check_denies", reopening_the_child)
    log.clear()
    # The filter names both: the child, reopened, no longer meets it and is kept by the delete,
    # then the parent's cascade deletes it.
    assert await chores.delete_many(Chore.status == "done", atomic=False) == 1
    assert await chores.find().count() == 0
    assert log == ["before_delete chore child", "after_delete chore child"]


@pytest.mark.parametrize("atomic", [True, False])
async def test_a_cascade_with_hooks_takes_the_documents_a_function_policy_repairs(
    ready: bsonic.Client, topology: str, atomic: bool, log: list[str]
) -> None:
    if atomic and topology == "standalone":
        pytest.skip("delete rules run in a transaction, which needs a replica set or a sharded cluster")
    notes = ready.model(Note)
    board = await ready.model(Board).create(Board(name="b"))
    await notes.collection.insert_one({"board": board.id, "label": 5})  # repaired by the function
    await board.delete(atomic=atomic)
    assert "before_delete note repaired" in log
    assert await notes.collection.count_documents({}) == 0
    # One the function leaves out cannot run its hooks: the delete is refused, nothing deleted.
    board = await ready.model(Board).create(Board(name="c"))
    await notes.collection.insert_one({"board": board.id, "label": [5]})
    with pytest.raises(bsonic.DocumentDecodeError) as raised:
        await board.delete(atomic=atomic)
    assert "so nothing was deleted" in "\n".join(raised.value.__notes__)
    assert f"a document of {notes.collection.full_name}; its _id is in .id" in (raised.value.message or "")
    assert str(raised.value.id) not in str(raised.value)
    assert await ready.model(Board).get(board.id) is not None
    assert await notes.collection.count_documents({}) == 1


async def test_a_plan_after_its_documents_are_gone_does_not_say_nothing_was_deleted(ready: bsonic.Client) -> None:
    from bsonic._delete_rules import Applying

    tags = ready.model(Tag)
    board = await ready.model(Board).create(Board(name="b"))
    await tags.collection.insert_one({"board": board.id, "label": 5})
    await ready.model(Board).collection.delete_one({"_id": board.id})
    applying = Applying(ready, None, "delete", Board, gone=True)  # as a plan again without a transaction is
    with pytest.raises(bsonic.DocumentDecodeError) as raised:
        await applying.plan(Board, [board.id])
    notes = "\n".join(raised.value.__notes__)
    assert "so the rules were not applied: fix or delete the document" in notes
    assert "nothing was deleted" not in notes


@pytest.mark.parametrize("atomic", [True, False])
async def test_a_cascade_with_hooks_refuses_a_document_that_does_not_fit_though_reads_skip_it(
    ready: bsonic.Client, topology: str, atomic: bool, log: list[str]
) -> None:
    if atomic and topology == "standalone":
        pytest.skip("delete rules run in a transaction, which needs a replica set or a sharded cluster")
    board = await ready.model(Board).create(Board(name="b"))
    tags = ready.model(Tag)
    await tags.create(Tag(board=Ref(board), label="fits"))
    await tags.collection.insert_one({"board": board.id, "label": 5})  # does not fit: reads skip it
    # Its hooks cannot run, and the cascade deletes what it read only: it would be left referring.
    with pytest.raises(bsonic.DocumentDecodeError) as raised:
        await board.delete(atomic=atomic)
    assert "a delete rule with hooks=True reads the Tag documents" in "\n".join(raised.value.__notes__)
    assert "on_decode_error" not in (raised.value.message or "")  # (a rule cannot be told to skip)
    assert await ready.model(Board).get(board.id) is not None  # nothing was deleted
    assert await tags.collection.count_documents({}) == 2
    assert await tags.find().count() == 2
    await board.delete(atomic=atomic, rules=False)
    assert log == ["after_delete board b"]
