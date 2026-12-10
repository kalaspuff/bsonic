"""Batches: what is refused before any request, and how each write's outcome settles it."""

from __future__ import annotations

import pickle
from datetime import datetime
from typing import Any

import pytest

import bsonic
from bsonic import Attr, field
from bsonic._core import decode, encode
from bsonic.batch import Answered, Part, Queued, prepare, requests, write_batch
from bsonic.repository import _Prepared, _Unresolved
from bsonic.testing import memory_client

URI = "mongodb://127.0.0.1:9/app"  # nothing listens: every test here fails if it sends a request


class Member(bsonic.Model, collection="members"):
    email: Attr[str]
    loud: Attr[bool] = field(default=False)
    version: Attr[str] = bsonic.version()

    __slots__ = ("events",)

    def _log(self, event: str) -> None:
        self.events = [*getattr(self, "events", []), event]

    @bsonic.before_save
    def saving(self) -> None:
        self._log("before_save")

    @bsonic.after_save
    def saved(self) -> None:
        self._log("after_save")
        if self.loud:
            raise RuntimeError(f"after_save of {self.email}")

    @bsonic.validator
    def check(self) -> None:
        if "@" not in self.email:
            raise ValueError("an email has an @")


class Note(bsonic.Model, collection="notes"):
    title: Attr[str]


class Address(bsonic.Document):
    city: Attr[str]


@pytest.fixture
def client() -> bsonic.Client:
    return bsonic.Client(URI)


def loaded(client: bsonic.Client, **values: Any) -> Member:
    """A Member as a repository reads it (bound, with its stored document)."""
    return client.model(Member)._load(bytes(encode({"_id": bsonic.ObjectId(), "version": "v1", **values})))


# ---- what is refused when a write is queued -----------------------------------------------------


def test_a_batch_writer_refuses_what_it_cannot_write(client: bsonic.Client) -> None:
    batch = client.batch_writer()
    with pytest.raises(TypeError, match=r"batch\.create\(\) takes an instance of a model, got str"):
        batch.create("ada")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="Address"):
        batch.put(Address(city="Lund"))  # type: ignore[arg-type]
    member = Member(email="ada@example.com")
    batch.create(member)
    with pytest.raises(ValueError, match=r"batch\.save\(\): the batch writes this Member instance already"):
        batch.save(member)
    with pytest.raises(TypeError, match="Note"):
        batch.update(Member(email="b@example.com"), Note.title.set("x"))
    with pytest.raises(TypeError):
        batch.save(Member(email="c@example.com"), condition=Note.title == "x")
    with pytest.raises(ValueError, match=r"Member\.save\(\): this instance was not read from MongoDB"):
        batch.save(Member(email="c@example.com"), condition=Member.loud == False)  # noqa: E712
    batch.save(loaded(client, email="e@example.com"), condition=Member.loud == False)  # noqa: E712
    with pytest.raises(TypeError):
        batch.delete(Member(email="d@example.com"), condition="email")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="needs an action"):
        batch.update(Note(title="a"))
    assert len(batch) == 2  # only the writes that were queued
    with pytest.raises(TypeError, match="ordered must be a bool"):
        client.batch_writer(ordered="yes")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match=r"write_concern must be a bsonic\.WriteConcern"):
        client.batch_writer(write_concern="majority")  # type: ignore[arg-type]


def test_a_batch_queues_the_update_of_an_instance_whose_earlier_update_is_unknown(client: bsonic.Client) -> None:
    # The batch settles the earlier update as it is sent (a read), as a write of its own does.
    def unresolved(instance: Any, *, kind: str = "update", checked: bool = False) -> Any:
        object.__setattr__(
            instance,
            "_bsonic_unresolved",
            _Unresolved(kind, instance.id, None, None, checked, None, {}, None, False),
        )
        return instance

    batch = client.batch_writer()
    batch.update(
        unresolved(client.model(Note)._load(encode({"_id": bsonic.ObjectId(), "title": "a"}))), Note.title.set("b")
    )
    batch.update(unresolved(Member(email="ada@example.com")), Member.loud.set(True))  # never read
    batch.update(unresolved(loaded(client, email="a@example.com"), checked=True), Member.loud.set(True))
    assert len(batch) == 3


async def test_repository_batches_refuse_what_they_cannot_write(client: bsonic.Client) -> None:
    members = client.model(Member)
    member = Member(email="ada@example.com")
    with pytest.raises(TypeError, match=r"batch_create\(\) takes an iterable of instances, got str"):
        await members.batch_create("ada")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="got Member"):
        await members.batch_put(member)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match=r"Repository\.batch_create\(\) of Member got a Note"):
        await members.batch_create([Note(title="a")])  # type: ignore[list-item]
    with pytest.raises(TypeError, match=r"batch_delete\(\) of Member got a Note"):
        await members.batch_delete([Note(title="a")])
    with pytest.raises(ValueError, match=r"batch_put\(\): a Member instance is given twice"):
        await members.batch_put([member, member])
    with pytest.raises(TypeError, match="ordered must be a bool"):
        await members.batch_delete([], ordered=1)  # type: ignore[arg-type]
    assert await members.batch_create([]) == bsonic.BatchWriteResult()  # nothing to send
    assert not hasattr(member, "events")  # no hook ran


# ---- what is refused when a batch is prepared ----------------------------------------------------


async def test_a_write_that_cannot_be_prepared_stops_the_batch_before_anything_is_sent(client: bsonic.Client) -> None:
    batch = client.batch_writer()
    first, invalid, last = Member(email="a@example.com"), Member(email="b@example.com"), Member(email="c@example.com")
    invalid.email = "nobody"  # model validators run as an instance is created, and as it is written
    for member in (first, invalid, last):
        batch.create(member)
    with pytest.raises(bsonic.ValidationError, match="an email has an @") as caught:
        await batch.flush()
    assert "(write 1 of the batch: create() of a Member)" in caught.value.__notes__
    assert len(batch) == 2  # the others stay queued
    assert first.events == ["before_save"]
    assert not first.is_loaded
    with pytest.raises(bsonic.ValidationError) as caught:
        await client.model(Member).batch_create([Member(email="ok@example.com"), invalid])
    assert "(write 1 of the batch: create() of a Member)" in caught.value.__notes__


async def queue_and_raise(batch: bsonic.BatchWriter, member: bsonic.Model) -> None:
    async with batch:
        batch.create(member)
        raise RuntimeError("stop")


async def test_a_batch_writer_whose_block_raises_sends_nothing(client: bsonic.Client) -> None:
    member = Member(email="ada@example.com")
    batch = client.batch_writer()
    with pytest.raises(RuntimeError, match="stop"):
        await queue_and_raise(batch, member)
    assert len(batch) == 1
    assert not hasattr(member, "events")


async def test_a_batch_that_finds_no_server_stays_queued() -> None:
    client = bsonic.Client(URI, server_selection_timeout=0.05)
    batch = client.batch_writer()
    batch.create(Member(email="a@example.com"))
    batch.create(Member(email="b@example.com"))
    with pytest.raises(bsonic.ServerSelectionError):
        await batch.flush()
    assert len(batch) == 2  # nothing was sent
    assert batch.result == bsonic.BatchWriteResult()
    await client.close()


# ---- how outcomes settle the writes ----------------------------------------------------------------


async def test_each_write_is_settled_by_its_outcome(client: bsonic.Client) -> None:
    members = client.model(Member)
    created, put_new, put_old, refused, unsent, lost = (Member(email=f"{n}@example.com") for n in range(6))
    queued = [
        Queued("create", members, created),
        Queued("put", members, put_new),
        Queued("put", members, put_old),
        Queued("create", members, refused),
        Queued("create", members, unsent),
        Queued("create", members, lost),
    ]
    prepared = await prepare(queued)
    refusal = bsonic.WriteError("Document failed validation")
    cause = bsonic.NetworkError("the connection broke")

    async def send(part: Part, answered: Answered) -> tuple[list[Any], Any, Any]:
        sent = requests(part)
        assert [request[0] for request in sent] == ["insert", "replace", "replace", "insert", "insert", "insert"]
        assert {request[1:3] for request in sent} == {("app", "members")}
        outcomes = [(0, None), (1, (0, 0, put_new.id)), (1, (1, 0, None)), (3, refusal), (4, None), (5, None)]
        return outcomes, None, cause

    with pytest.raises(bsonic.BatchWriteError) as caught:
        await write_batch(prepared, send)
    error = caught.value
    assert error.result == bsonic.BatchWriteResult(created=2, replaced=1)
    assert error.operation == "bulk_write"
    assert not error.retryable
    assert [(failed.kind, failed.target, failed.model) for failed in error.failed] == [
        ("create", refused, Member),
        ("create", lost, Member),
    ]
    assert error.failed[0].error is refusal
    unknown = error.failed[1].error
    assert isinstance(unknown, bsonic.WriteOutcomeUnknownError)
    assert unknown.__cause__ is cause
    assert "may have been applied" in str(unknown)
    assert [(write.kind, write.target, write.model) for write in error.unsent] == [("create", unsent, Member)]
    assert str(error).startswith(
        "2 of the batch's 6 writes failed, the first (create() of a Member) with WriteError: Document failed "
        "validation; 1 was not sent"
    )
    for member in (created, put_new, put_old):
        assert member.is_loaded
        assert member.events == ["before_save", "after_save"]
    for member in (refused, unsent, lost):
        assert not member.is_loaded
        assert member.events == ["before_save"]


async def test_a_write_concern_error_leaves_the_writes_written(client: bsonic.Client) -> None:
    member = Member(email="a@example.com")
    prepared = await prepare([Queued("create", client.model(Member), member)])
    concern = bsonic.WriteConcernError("waiting for replication timed out")

    async def send(part: Part, answered: Answered) -> tuple[list[Any], Any, Any]:
        return [(0, None)], concern, None

    with pytest.raises(bsonic.BatchWriteError, match="not acknowledged as the write concern asks") as caught:
        await write_batch(prepared, send)
    assert caught.value.write_concern_error is concern
    assert caught.value.failed == ()
    assert caught.value.result == bsonic.BatchWriteResult(created=1)
    assert member.is_loaded


async def test_hooks_after_the_writes_all_run_before_one_that_raised_is_raised(client: bsonic.Client) -> None:
    members = client.model(Member)
    loud, quiet = Member(email="loud@example.com", loud=True), Member(email="q@example.com")
    refused = Member(email="r@example.com")
    prepared = await prepare([Queued("create", members, loud), Queued("create", members, quiet)])

    async def inserted(part: Part, answered: Answered) -> tuple[list[Any], Any, Any]:
        return [(0, None)] * len(part), None, None

    with pytest.raises(RuntimeError, match=r"after_save of loud@example\.com"):
        await write_batch(prepared, inserted)
    assert quiet.events == ["before_save", "after_save"]
    assert loud.is_loaded
    # With failed writes too, the batch's error is raised, from the hook's.
    loud = Member(email="loud2@example.com", loud=True)
    prepared = await prepare([Queued("create", members, loud), Queued("create", members, refused)])

    async def one_refused(part: Part, answered: Answered) -> tuple[list[Any], Any, Any]:
        return [(0, None), (3, bsonic.WriteError("refused"))], None, None

    with pytest.raises(bsonic.BatchWriteError) as caught:
        await write_batch(prepared, one_refused)
    assert isinstance(caught.value.__cause__, RuntimeError)


async def test_a_delete_of_a_document_that_is_gone_is_no_error(client: bsonic.Client) -> None:
    members = client.model(Member)
    by_id = bsonic.ObjectId()
    gone = loaded(client, email="gone@example.com")
    prepared = await prepare(
        [
            Queued("delete", members, by_id, plan=members._plan_delete(by_id, None, {}, "batch_delete")),
            Queued("delete", members, gone, plan=members._plan_delete(gone, None, {}, "batch_delete")),
        ]
    )
    assert decode(bytes(encode(prepared[0][1].filter or {}))) == {"_id": {"$eq": by_id}}
    assert decode(bytes(encode(prepared[1][1].filter or {}))) == {"_id": {"$eq": gone.id}, "version": {"$eq": "v1"}}

    async def deleted(part: Part, answered: Answered) -> tuple[list[Any], Any, Any]:
        return [(2, 0), (2, 1)], None, None

    assert await write_batch(prepared, deleted) == bsonic.BatchWriteResult(deleted=1)
    assert not gone.is_loaded


async def test_an_ordered_batch_goes_in_parts_that_end_at_writes_that_may_match_nothing(
    client: bsonic.Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    members = client.model(Member)

    def batch() -> list[Queued]:
        changed = loaded(client, email="b@example.com")
        changed.email = "b2@example.com"
        return [
            Queued("create", members, Member(email="a@example.com")),
            Queued("save", members, changed),  # an update of the version read: it may match nothing
            Queued("create", members, Member(email="c@example.com")),
        ]

    parts: list[list[str]] = []

    async def matched(part: Part, answered: Answered) -> tuple[list[Any], Any, Any]:
        parts.append([request[0] for request in requests(part)])
        return [(0, None) if request[0] == "insert" else (1, (1, 1, None)) for request in requests(part)], None, None

    done = await write_batch(await prepare(batch()), matched, ordered=True)
    assert done == bsonic.BatchWriteResult(created=2, updated=1)
    assert parts == [["insert", "update"], ["insert"]]
    parts.clear()
    assert await write_batch(await prepare(batch()), matched) == done  # unordered: one request
    assert parts == [["insert", "update", "insert"]]

    # The save matched nothing: the batch stops there, and its error is read once.
    reads: list[str] = []

    async def refusal(self: _Prepared, what: str) -> bsonic.BsonicError:
        reads.append(what)
        return bsonic.VersionConflictError("the version read is stale")

    monkeypatch.setattr(_Prepared, "refusal", refusal)
    queued = batch()

    async def stale(part: Part, answered: Answered) -> tuple[list[Any], Any, Any]:
        parts.append([request[0] for request in requests(part)])
        return [(0, None), (1, (0, 0, None))], None, None

    parts.clear()
    with pytest.raises(bsonic.BatchWriteError) as caught:
        await write_batch(await prepare(queued), stale, ordered=True)
    error = caught.value
    assert parts == [["insert", "update"]]
    assert reads == ["save"]
    assert [(failed.kind, type(failed.error)) for failed in error.failed] == [("save", bsonic.VersionConflictError)]
    assert [(unsent.kind, unsent.target) for unsent in error.unsent] == [("create", queued[2].target)]
    assert error.result == bsonic.BatchWriteResult(created=1)
    assert queued[0].target.is_loaded
    assert not queued[2].target.is_loaded


async def test_an_ordered_batch_goes_on_after_a_delete_of_a_document_that_is_gone(
    client: bsonic.Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    members = client.model(Member)
    gone = loaded(client, email="gone@example.com")  # its delete checks the version read

    async def refusal(self: _Prepared, what: str) -> bsonic.BsonicError:
        return bsonic.DocumentNotFoundError("no document has this id", model=Member, id=gone.id)

    monkeypatch.setattr(_Prepared, "refusal", refusal)
    queued = [
        Queued("delete", members, gone, plan=members._plan_delete(gone, None, {}, "delete")),
        Queued("create", members, Member(email="new@example.com")),
    ]
    parts: list[list[str]] = []

    async def send(part: Part, answered: Answered) -> tuple[list[Any], Any, Any]:
        parts.append([request[0] for request in requests(part)])
        return [(2, 0) if request[0] == "delete" else (0, None) for request in requests(part)], None, None

    assert await write_batch(await prepare(queued), send, ordered=True) == bsonic.BatchWriteResult(created=1)
    assert parts == [["delete"], ["insert"]]


async def test_an_ordered_batch_writer_keeps_no_write_queued_once_a_part_was_sent(
    client: bsonic.Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    async def bulk_write(self: bsonic.Client, requests: list[Any], **options: Any) -> tuple[list[Any], Any, Any]:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise bsonic.ServerSelectionError("no server")
        answer = [(0, None) if request[0] == "insert" else (1, (1, 1, None)) for request in requests], None, None
        options["answered"](answer)  # as Client._bulk_write does, before middleware sees it
        return answer

    monkeypatch.setattr(bsonic.Client, "_bulk_write", bulk_write)
    changed = loaded(client, email="b@example.com")
    changed.email = "b2@example.com"
    last = Member(email="c@example.com")
    batch = client.batch_writer(ordered=True)
    batch.create(Member(email="a@example.com"))
    batch.save(changed)
    batch.create(last)
    with pytest.raises(bsonic.BatchWriteError) as caught:
        await batch.flush()
    error = caught.value
    assert isinstance(error.__cause__, bsonic.ServerSelectionError)
    assert [unsent.target for unsent in error.unsent] == [last]
    assert error.result == bsonic.BatchWriteResult(created=1, updated=1)
    assert batch.result == error.result
    assert len(batch) == 0  # the first part was written: nothing is sent again
    # When the first part is not sent, nothing is, and every write stays queued.
    calls = 1
    batch.create(Member(email="d@example.com"))
    with pytest.raises(bsonic.ServerSelectionError):
        await batch.flush()
    assert len(batch) == 1


class Entry(bsonic.Model, collection="entries", database="audit"):
    note: Attr[str]


class Pet(bsonic.Model, collection="pets", type_attribute="kind"):
    name: Attr[str]


class Dog(Pet, entity="dog"):
    pass


class Cat(Pet, entity="cat"):
    pass


async def test_a_batch_goes_in_a_part_for_each_database(client: bsonic.Client) -> None:
    members, notes, entries = client.model(Member), client.model(Note), client.model(Entry)

    def batch() -> list[Queued]:
        return [
            Queued("create", members, Member(email="a@example.com")),
            Queued("create", entries, Entry(note="a")),
            Queued("create", notes, Note(title="a")),
            Queued("create", entries, Entry(note="b")),
        ]

    parts: list[list[tuple[str, str]]] = []

    async def inserted(part: Part, answered: Answered) -> tuple[list[Any], Any, Any]:
        parts.append([request[1:3] for request in requests(part)])
        return [(0, None)] * len(part), None, None

    assert await write_batch(await prepare(batch()), inserted) == bsonic.BatchWriteResult(created=4)
    assert parts == [[("app", "members"), ("app", "notes")], [("audit", "entries"), ("audit", "entries")]]
    # In order, a part ends before a write to another database.
    parts.clear()
    assert await write_batch(await prepare(batch()), inserted, ordered=True) == bsonic.BatchWriteResult(created=4)
    assert parts == [[("app", "members")], [("audit", "entries")], [("app", "notes")], [("audit", "entries")]]


async def test_a_part_of_a_batch_that_is_not_sent_leaves_the_others_written(client: bsonic.Client) -> None:
    members, entries = client.model(Member), client.model(Entry)
    member, entry = Member(email="a@example.com"), Entry(note="a")
    prepared = await prepare([Queued("create", members, member), Queued("create", entries, entry)])
    refused = PermissionError("not this database")

    async def guarded(part: Part, answered: Answered) -> tuple[list[Any], Any, Any]:
        if requests(part)[0][1] == "audit":
            raise refused
        return [(0, None)] * len(part), None, None

    with pytest.raises(bsonic.BatchWriteError) as caught:
        await write_batch(prepared, guarded)
    assert caught.value.__cause__ is refused
    assert [write.target for write in caught.value.unsent] == [entry]
    assert caught.value.result == bsonic.BatchWriteResult(created=1)
    assert member.is_loaded
    assert not entry.is_loaded
    # When no part is sent, what the first raised is raised.
    prepared = await prepare([Queued("create", entries, Entry(note="b"))])
    with pytest.raises(PermissionError):
        await write_batch(prepared, guarded)


async def test_a_part_whose_middleware_raised_after_the_answer_is_settled_from_it(client: bsonic.Client) -> None:
    members, entries = client.model(Member), client.model(Entry)
    late = RuntimeError("the audit failed after the write")

    async def audited(part: Part, answered: Answered) -> tuple[list[Any], Any, Any]:
        answer = [(0, None)] * len(part), None, None
        answered(answer)  # the server answered; then middleware raises
        if requests(part)[0][1] == "app":
            raise late
        return answer

    # Unordered, every part goes and is settled from its answer; then the middleware's exception.
    member, entry = Member(email="a@example.com"), Entry(note="a")
    prepared = await prepare([Queued("create", members, member), Queued("create", entries, entry)])
    settled: list[bsonic.BatchWriteResult] = []
    with pytest.raises(RuntimeError) as caught:
        await write_batch(prepared, audited, settled=settled.append)
    assert caught.value is late
    assert settled == [bsonic.BatchWriteResult(created=2)]
    assert member.is_loaded
    assert member.events == ["before_save", "after_save"]
    assert entry.is_loaded
    # In order, the batch stops after that part: the writes that follow are not sent.
    first, second = Member(email="b@example.com"), Entry(note="b")
    prepared = await prepare([Queued("create", members, first), Queued("create", entries, second)])
    with pytest.raises(bsonic.BatchWriteError) as stopped:
        await write_batch(prepared, audited, ordered=True)
    assert stopped.value.__cause__ is late
    assert [write.target for write in stopped.value.unsent] == [second]
    assert stopped.value.result == bsonic.BatchWriteResult(created=1)
    assert first.is_loaded
    assert not second.is_loaded


async def test_a_batch_writer_never_queues_again_what_the_server_answered(
    client: bsonic.Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def bulk_write(self: bsonic.Client, writes: list[Any], **options: Any) -> tuple[list[Any], Any, Any]:
        options["answered"](([(0, None)] * len(writes), None, None))
        raise RuntimeError("middleware raised after the server answered")

    monkeypatch.setattr(bsonic.Client, "_bulk_write", bulk_write)
    member = Member(email="a@example.com")
    batch = client.batch_writer()
    batch.create(member)
    with pytest.raises(RuntimeError, match="after the server answered"):
        await batch.flush()
    assert len(batch) == 0
    assert batch.result == bsonic.BatchWriteResult(created=1)
    assert member.is_loaded
    assert await batch.flush() == bsonic.BatchWriteResult()  # nothing is sent again


async def test_a_batch_writer_counts_what_it_wrote_when_a_hook_raises(
    client: bsonic.Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def bulk_write(self: bsonic.Client, writes: list[Any], **options: Any) -> tuple[list[Any], Any, Any]:
        answer = [(0, None)] * len(writes), None, None
        options["answered"](answer)
        return answer

    monkeypatch.setattr(bsonic.Client, "_bulk_write", bulk_write)
    batch = client.batch_writer()
    batch.create(Member(email="loud@example.com", loud=True))
    batch.create(Member(email="quiet@example.com"))
    with pytest.raises(RuntimeError, match=r"after_save of loud@example\.com"):
        await batch.flush()
    assert batch.result == bsonic.BatchWriteResult(created=2)
    assert len(batch) == 0


async def test_middleware_sees_what_each_request_of_a_batch_writer_writes_to(
    client: bsonic.Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    targets: list[Any] = []

    async def bulk_write(self: bsonic.Client, writes: list[Any], **options: Any) -> tuple[list[Any], Any, Any]:
        targets.append(options["target"])
        return [(0, None)] * len(writes), None, None

    monkeypatch.setattr(bsonic.Client, "_bulk_write", bulk_write)
    async with client.batch_writer() as batch:
        batch.create(Member(email="a@example.com"))
        batch.create(Entry(note="a"))
    async with client.batch_writer() as batch:
        batch.create(Member(email="b@example.com"))
        batch.create(Note(title="b"))
    async with client.batch_writer() as batch:
        batch.create(Dog(name="Rex"))
        batch.create(Cat(name="Tom"))
    async with client.batch_writer() as batch:
        batch.create(Dog(name="Fido"))
    named = [
        (type(target).__name__, target.name, getattr(target, "_model", None), getattr(target, "database", None))
        for target in targets
    ]
    app, audit = client["app"], client["audit"]
    assert named == [
        ("Collection", "members", Member, app),  # its collection, of its model
        ("Collection", "entries", Entry, audit),
        ("Database", "app", None, None),  # the database of the collections it writes to
        ("Collection", "pets", None, app),  # models that share the collection: it names none
        ("Collection", "pets", Dog, app),
    ]


# ---- results and errors ------------------------------------------------------------------------------


def test_batch_results_add_up() -> None:
    total = bsonic.BatchWriteResult(created=1, deleted=2) + bsonic.BatchWriteResult(
        created=1, replaced=1, updated=3, found_applied=2
    )
    assert total == bsonic.BatchWriteResult(created=2, replaced=1, updated=3, deleted=2, found_applied=2)
    assert total.written == 8  # the writes found applied are counted by their kind
    assert bsonic.BatchWriteResult().written == 0


def test_batch_write_errors_pickle_with_their_writes() -> None:
    member = Member(email="a@example.com")
    error = bsonic.BatchWriteError(
        "1 of the batch's 2 writes failed",
        failed=[bsonic.FailedWrite("create", member, Member, bsonic.WriteError("refused"))],
        unsent=[bsonic.BatchWrite("delete", bsonic.ObjectId(), Member)],
        result=bsonic.BatchWriteResult(created=1),
    )
    copy = pickle.loads(pickle.dumps(error))
    assert type(copy) is bsonic.BatchWriteError
    assert str(copy) == str(error)
    assert copy.failed[0].target == member
    assert isinstance(copy.failed[0].error, bsonic.WriteError)
    assert copy.unsent == error.unsent
    assert copy.result == error.result
    assert copy.write_concern_error is None


class Stamped(bsonic.Model, collection="stamped"):
    email: Attr[str] = field(validators=(str.lower,))
    created_at: Attr[datetime] = bsonic.created_at()
    version: Attr[str] = bsonic.version()


async def test_creates_without_before_save_hooks_are_prepared_as_those_with_them() -> None:
    """A batch prepares creates of models without ``before_save`` hooks without a coroutine (#139): the same writes."""
    async with memory_client() as client:
        plain, hooked = [Note(title=str(n)) for n in range(3)], [Member(email=f"{n}@x") for n in range(3)]
        stamped = [Stamped(email="ADA@X")]
        seen: list[str] = []

        def clients(instance: Note, context: bsonic.HookContext) -> None:
            seen.append(f"{context.operation} {instance.title}")

        assert (await client.model(Note).batch_create(plain)).created == 3
        assert client.model(Note)._prepare_create_now(Note(title="x")) is not None  # no coroutine
        client.hook("before_save", Note, clients)  # a client's hook of the model makes it take the coroutine
        assert client.model(Note)._prepare_create_now(Note(title="x")) is None
        more = [Note(title="a"), Note(title="b")]
        assert (await client.model(Note).batch_create(more)).created == 2
        assert seen == ["create a", "create b"]
        assert (await client.model(Member).batch_create(hooked)).created == 3
        assert [member.events for member in hooked] == [["before_save", "after_save"]] * 3
        assert (await client.model(Stamped).batch_create(stamped)).created == 1
        [read] = await client.model(Stamped).find().all()
        assert (read.email, read.version, read.created_at) == ("ada@x", stamped[0].version, stamped[0].created_at)
        assert await client.model(Note).find().count() == 5
        with pytest.raises(TypeError, match=r"use client\.model"):
            await client.model(Note).batch_create([Member(email="a@x")])  # type: ignore[list-item]
