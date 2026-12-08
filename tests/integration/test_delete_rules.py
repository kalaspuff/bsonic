"""Delete rules of references (``field(on_delete=...)``): what each delete does to the documents that refer to it."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Annotated, Any, override

import pytest

import bsonic
from bsonic import Attr, Ref, field
from bsonic._delete_rules import MAX_DEPTH, Applying
from tests.integration.conftest import FailPoints, cancel_once_held


class Author(bsonic.Model, collection="dr_authors"):
    name: Attr[str] = field(default="")

    __slots__ = ("events",)

    @bsonic.before_delete
    def before_delete(self) -> None:
        self.events = [*getattr(self, "events", []), "before_delete"]

    @bsonic.after_delete
    def after_delete(self) -> None:
        self.events = [*getattr(self, "events", []), "after_delete"]


class Book(bsonic.Model, collection="dr_books"):
    title: Attr[str] = field(default="")
    author: Attr[Ref[Author]] = field(on_delete="cascade", index=True)


class Review(bsonic.Model, collection="dr_reviews"):
    book: Attr[Ref[Book] | None] = field(default=None, on_delete="nullify", index=True)
    updated_at: Attr[datetime] = bsonic.updated_at()
    version: Attr[str] = bsonic.version()


class Shelf(bsonic.Model, collection="dr_shelves"):
    books: Attr[list[Ref[Book]]] = field(default_factory=list, on_delete="pull", index=True)


class Loan(bsonic.Model, collection="dr_loans"):
    book: Attr[Ref[Book]] = field(on_delete="deny", index=True)


class Prize(bsonic.Model, collection="dr_prizes"):
    author: Attr[Ref[Author]] = field(on_delete="deny", index=True)


class Node(bsonic.Model, collection="dr_nodes"):
    parent: Attr[Ref[Node] | None] = field(default=None, on_delete="cascade", index=True)


class Series(bsonic.Model, collection="dr_series"):
    name: Attr[str] = field(default="")


class Volume(bsonic.Model, collection="dr_volumes"):
    series: Attr[Ref[Series]] = field(on_delete="cascade", index=True)
    sequel_of: Attr[Ref[Volume] | None] = field(default=None, on_delete="deny", index=True)


class Pet(bsonic.Model, collection="dr_pets"):
    name: Attr[str] = field(default="")


class Dog(Pet, entity="dog"):
    pass


class Cat(Pet, entity="cat"):
    pass


class Collar(bsonic.Model, collection="dr_collars"):
    dog: Attr[Ref[Dog]] = field(on_delete="cascade", index=True)


class Owner(bsonic.Model, collection="dr_owners"):
    name: Attr[str] = field(default="")


class Item(bsonic.Model, collection="dr_items"):
    owner: Attr[Ref[Owner] | None] = field(default=None, index=True)


class Signed(Item, entity="signed"):
    owner: Attr[Ref[Owner] | None] = field(default=None, on_delete="cascade", index=True)


class Unsigned(Item, entity="unsigned"):
    pass


class Writer(bsonic.PydanticModel, collection="dr_writers"):
    name: str = ""


class Post(bsonic.PydanticModel, collection="dr_posts"):
    writer: Annotated[Ref[Writer], bsonic.OnDelete("cascade"), bsonic.Indexed()]
    editor: Annotated[Ref[Writer] | None, bsonic.OnDelete("nullify"), bsonic.Indexed()] = None


class Board(bsonic.Model, collection="dr_boards"):
    name: Attr[str] = field(default="")


class CardRepository(bsonic.Repository["Card"]):
    """Leaves the archived cards out of its reads, as the soft-delete pattern does."""

    @override
    def find(self, *conditions: bsonic.Condition | bool) -> bsonic.Query[Card]:
        return super().find(Card.archived == False, *conditions)  # noqa: E712


class Card(bsonic.Model, collection="dr_cards", repository=CardRepository):
    board: Attr[Ref[Board]] = field(on_delete="cascade", index=True)
    archived: Attr[bool] = field(default=False)


class Sticker(bsonic.Model, collection="dr_stickers"):
    card: Attr[Ref[Card] | None] = field(default=None, on_delete="nullify", index=True)


class PinRepository(bsonic.Repository["Pin"]):
    """Leaves the archived pins out of its reads."""

    @override
    def find(self, *conditions: bsonic.Condition | bool) -> bsonic.Query[Pin]:
        return super().find(Pin.archived == False, *conditions)  # noqa: E712


class Pin(bsonic.Model, collection="dr_pins", repository=PinRepository):
    board: Attr[Ref[Board]] = field(on_delete="deny", index=True)
    archived: Attr[bool] = field(default=False)


MODELS = (
    *(Author, Book, Review, Shelf, Loan, Prize, Node, Series, Volume, Pet, Collar, Owner, Item, Writer, Post),
    *(Board, Card, Sticker, Pin),
)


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
    return models


@pytest.fixture
async def library(ready: bsonic.Client, replicated: None) -> bsonic.Client:
    return ready


class Shelved:
    """An author with two books, a review and a shelf of them, and another author's book."""

    def __init__(self, client: bsonic.Client) -> None:
        self.client = client

    async def make(self) -> Shelved:
        client = self.client
        self.author = await client.model(Author).create(Author(name="Ada"))
        self.other = await client.model(Author).create(Author(name="Bob"))
        self.first = await client.model(Book).create(Book(title="one", author=Ref(self.author)))
        self.second = await client.model(Book).create(Book(title="two", author=Ref(self.author)))
        self.kept = await client.model(Book).create(Book(title="kept", author=Ref(self.other)))
        self.review = await client.model(Review).create(Review(book=Ref(self.first)))
        self.shelf = await client.model(Shelf).create(Shelf(books=[Ref(self.first), Ref(self.kept), Ref(self.second)]))
        return self

    async def applied(self) -> None:
        """The rules of a delete of the author applied: its books deleted, the review and the shelf without them."""
        client = self.client
        assert await client.model(Author).get(self.author.id) is None
        books = client.model(Book).find(Book.id.is_in([self.first.id, self.second.id, self.kept.id]))
        assert [book.title for book in await books.all()] == ["kept"]
        review = await client.model(Review).get_or_raise(self.review.id)
        assert review.book is None
        assert review.version != self.review.version  # changed: an instance read before conflicts
        assert [ref.id for ref in (await client.model(Shelf).get_or_raise(self.shelf.id)).books] == [self.kept.id]

    async def untouched(self) -> None:
        """Nothing was deleted or changed."""
        client = self.client
        assert await client.model(Author).get(self.author.id) is not None
        books = client.model(Book).find(Book.id.is_in([self.first.id, self.second.id, self.kept.id]))
        assert sorted(book.title for book in await books.all()) == ["kept", "one", "two"]
        book = (await client.model(Review).get_or_raise(self.review.id)).book
        assert book is not None
        assert book.id == self.first.id
        assert len((await client.model(Shelf).get_or_raise(self.shelf.id)).books) == 3


type Delete = Callable[[bsonic.Client, Author], Awaitable[Any]]


async def by_instance(client: bsonic.Client, author: Author) -> Any:
    return await author.delete()


async def by_id(client: bsonic.Client, author: Author) -> Any:
    return await client.model(Author).delete(author.id)


async def by_instance_not_returning(client: bsonic.Client, author: Author) -> Any:
    assert await author.delete(returning=False) is True
    assert await author.delete(returning=False) is False  # gone: its rules applied once


async def by_id_not_returning(client: bsonic.Client, author: Author) -> Any:
    assert await client.model(Author).delete(author.id, returning=False) is True


async def by_filter(client: bsonic.Client, author: Author) -> Any:
    return await client.model(Author).delete_many(Author.id == author.id)


async def by_query(client: bsonic.Client, author: Author) -> Any:
    return await client.model(Author).find(Author.name == author.name).delete()


async def by_find_one_and_delete(client: bsonic.Client, author: Author) -> Any:
    return await client.model(Author).find_one_and_delete(Author.name == author.name)


async def in_a_transaction(client: bsonic.Client, author: Author) -> Any:
    async with client.transaction() as tx:
        tx.delete(author)


async def in_a_transaction_by_id(client: bsonic.Client, author: Author) -> Any:
    async with client.transaction() as tx:
        tx.update_many(Book.title == "nothing", Book.title.set("x"))  # a write before it
        tx.delete(author.id, model=Author)


async def in_a_transaction_by_filter(client: bsonic.Client, author: Author) -> Any:
    async with client.transaction() as tx:
        tx.delete_many(Author.name == author.name)


async def in_a_session_transaction(client: bsonic.Client, author: Author) -> Any:
    async def work(session: bsonic.Session) -> Any:
        return await session.model(Author).delete(author.id)

    return await client.run_transaction(work)


async def in_a_session_transaction_by_filter(client: bsonic.Client, author: Author) -> Any:
    async def work(session: bsonic.Session) -> Any:
        return await session.model(Author).delete_many(Author.name == author.name)

    return await client.run_transaction(work)


async def in_a_session_transaction_find_one_and_delete(client: bsonic.Client, author: Author) -> Any:
    async def work(session: bsonic.Session) -> Any:
        return await session.model(Author).find_one_and_delete(Author.name == author.name)

    return await client.run_transaction(work)


DELETES: list[Delete] = [
    by_instance,
    by_id,
    by_instance_not_returning,
    by_id_not_returning,
    by_filter,
    by_query,
    by_find_one_and_delete,
    in_a_transaction,
    in_a_transaction_by_id,
    in_a_transaction_by_filter,
    in_a_session_transaction,
    in_a_session_transaction_by_filter,
    in_a_session_transaction_find_one_and_delete,
]


@pytest.mark.parametrize("delete", DELETES, ids=[delete.__name__ for delete in DELETES])
async def test_every_delete_applies_the_rules_of_the_references_to_it(library: bsonic.Client, delete: Delete) -> None:
    shelved = await Shelved(library).make()
    await delete(library, shelved.author)
    await shelved.applied()


@pytest.mark.parametrize("delete", DELETES, ids=[delete.__name__ for delete in DELETES])
async def test_every_delete_is_refused_while_a_deny_rule_holds(library: bsonic.Client, delete: Delete) -> None:
    shelved = await Shelved(library).make()
    await library.model(Prize).create(Prize(author=Ref(shelved.author)))
    with pytest.raises((bsonic.ReferencedError, bsonic.TransactionCanceledError)) as caught:
        await delete(library, shelved.author)
    error = caught.value
    if isinstance(error, bsonic.TransactionCanceledError):
        assert [type(item) for item in error.errors] == [bsonic.ReferencedError]
        assert [reason.code for reason in error.cancellation_reasons if reason.error] == ["ConditionalCheckFailed"]
        error = error.errors[0]
    assert isinstance(error, bsonic.ReferencedError)
    assert isinstance(error, bsonic.ConditionalCheckFailedError)
    assert (error.model, error.field, error.target) == (Prize, "author", Author)
    assert "Prize.author refers to it, and declares on_delete='deny', so nothing was deleted" in str(error)
    assert str(shelved.author.id) not in str(error)  # a model and a field, never an id
    await shelved.untouched()


async def test_a_delete_runs_its_hooks_once_and_its_rules_commands_are_seen(library: bsonic.Client) -> None:
    shelved = await Shelved(library).make()
    author = shelved.author
    with bsonic.collect() as seen:
        assert await author.delete() is not None
    assert author.events == ["before_delete", "after_delete"]  # the root's hooks: cascaded documents run none
    commands = [(record.command, record.collection) for record in seen.records]
    assert commands[0] == ("findAndModify", "dr_authors")
    assert ("delete", "dr_books") in commands
    assert ("update", "dr_reviews") in commands
    assert ("update", "dr_shelves") in commands
    assert commands[-1][0] == "commitTransaction"
    assert {record.model for record in seen.records if record.collection} >= {"Author", "Book", "Review", "Shelf"}
    await shelved.applied()


async def test_a_deny_rule_reached_through_a_cascade_refuses_the_delete(library: bsonic.Client) -> None:
    shelved = await Shelved(library).make()
    await library.model(Loan).create(Loan(book=Ref(shelved.second)))
    with pytest.raises(bsonic.ReferencedError, match=r"Loan.book refers to a Book that it deletes in cascade") as got:
        await shelved.author.delete()
    assert (got.value.model, got.value.field, got.value.target) == (Loan, "book", Book)
    await shelved.untouched()
    with pytest.raises(bsonic.ReferencedError):
        await library.model(Author).delete(shelved.author, atomic=False)  # checked before anything is written
    await shelved.untouched()


async def test_a_transaction_that_removes_the_denied_reference_too_may_delete(library: bsonic.Client) -> None:
    shelved = await Shelved(library).make()
    prize = await library.model(Prize).create(Prize(author=Ref(shelved.author)))
    async with library.transaction() as tx:
        tx.delete(shelved.author)
        tx.delete(prize)  # after it: the rule is checked once every write was sent
    await shelved.applied()


async def test_a_failing_step_of_a_rule_rolls_the_delete_back(library: bsonic.Client, fail_points: FailPoints) -> None:
    shelved = await Shelved(library).make()
    async with fail_points.fail(["update"], errorCode=2):  # BadValue: the nullify of the review fails
        with pytest.raises(bsonic.BsonicError):
            await shelved.author.delete()
    await shelved.untouched()


async def test_a_delete_cancelled_while_its_commit_runs_is_settled_once_the_commit_ended(
    library: bsonic.Client, fail_points: FailPoints
) -> None:
    shelved = await Shelved(library).make()
    author = shelved.author
    async with fail_points.fail(["commitTransaction"], blockConnection=True, blockTimeMS=500):
        await cancel_once_held(author.delete(), fail_points)  # the commit goes on without its caller
        # The instance remembers a delete whose call was cancelled: its next write waits for the
        # core to end the commit before the read that settles it.
        unresolved = author._bsonic_unresolved  # pyright: ignore[reportAttributeAccessIssue]
        assert (unresolved.kind, unresolved.cancelled) == ("delete", True)
        with bsonic.collect() as seen:
            assert await author.delete() is None  # applied, with its rules: nothing more is sent
    assert [record.command for record in seen.records] == ["find"]
    await shelved.applied()


async def test_without_rules_the_references_are_left_dangling(ready: bsonic.Client) -> None:
    shelved = await Shelved(ready).make()
    await ready.model(Prize).create(Prize(author=Ref(shelved.author)))
    assert await shelved.author.delete(rules=False) is not None
    assert await ready.model(Author).get(shelved.author.id) is None
    assert sorted(book.title for book in await ready.model(Book).find().all()) == ["kept", "one", "two"]
    assert await ready.model(Author).delete_many(Author.name == "Bob", rules=False) == 1


async def test_atomic_false_applies_the_rules_without_a_transaction(ready: bsonic.Client) -> None:
    shelved = await Shelved(ready).make()
    with bsonic.collect() as seen:
        assert await shelved.author.delete(atomic=False) is not None
    assert "commitTransaction" not in [record.command for record in seen.records]
    await shelved.applied()
    shelved = await Shelved(ready).make()
    assert await ready.model(Author).find(Author.name == "Ada").delete(atomic=False) == 1
    await shelved.applied()
    shelved = await Shelved(ready).make()
    assert await shelved.author.delete(atomic=False, returning=False) is True
    await shelved.applied()


async def test_atomic_false_applies_only_the_rules_of_the_documents_it_deleted(
    ready: bsonic.Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    authors = ready.model(Author)
    ada = await authors.create(Author(name="x"))
    bob = await authors.create(Author(name="x"))
    ada_book = await ready.model(Book).create(Book(author=Ref(ada)))
    bob_book = await ready.model(Book).create(Book(author=Ref(bob)))
    check_denies = Applying.check_denies

    async def renaming_bob(self: Applying) -> None:  # another writer, between the read of the ids and the delete
        monkeypatch.setattr(Applying, "check_denies", check_denies)
        await authors.update(bob.id, Author.name.set("y"))
        await check_denies(self)

    monkeypatch.setattr(Applying, "check_denies", renaming_bob)
    assert await authors.delete_many(Author.name == "x", atomic=False) == 1
    assert await authors.get(ada.id) is None
    assert await ready.model(Book).get(ada_book.id) is None
    assert await authors.get(bob.id) is not None  # kept, and so is his book
    assert await ready.model(Book).get(bob_book.id) is not None


async def test_atomic_false_applies_only_the_rules_of_the_documents_its_cascades_deleted(
    ready: bsonic.Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    authors = ready.model(Author)
    ada = await authors.create(Author(name="Ada"))
    bob = await authors.create(Author(name="Bob"))
    books = ready.model(Book)
    gone = await books.create(Book(title="gone", author=Ref(ada)))
    moved = await books.create(Book(title="moved", author=Ref(ada)))
    reviews = [await ready.model(Review).create(Review(book=Ref(book))) for book in (gone, moved)]
    shelf = await ready.model(Shelf).create(Shelf(books=[Ref(gone), Ref(moved)]))
    check_denies = Applying.check_denies

    async def moving_a_book(self: Applying) -> None:  # another writer, between the plan and the delete
        monkeypatch.setattr(Applying, "check_denies", check_denies)
        await books.update(moved.id, Book.author.set(Ref(bob)))
        await check_denies(self)

    monkeypatch.setattr(Applying, "check_denies", moving_a_book)
    await authors.delete(ada.id, atomic=False)
    assert await books.get(gone.id) is None
    assert await books.get(moved.id) is not None  # Bob's now: kept by the cascade
    # The rules of the book it deleted were applied, and those of the book it kept were not.
    gone_review, moved_review = [await ready.model(Review).get_or_raise(review.id) for review in reviews]
    assert gone_review.book is None
    assert moved_review.book == Ref(moved)
    assert [ref.id for ref in (await ready.model(Shelf).get_or_raise(shelf.id)).books] == [moved.id]


async def test_atomic_false_keeps_what_is_below_a_document_a_cascade_kept(
    ready: bsonic.Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    nodes = ready.model(Node)
    root = await nodes.create(Node())
    other = await nodes.create(Node())
    chain = [root]
    for _ in range(3):  # root <- n1 <- n2 <- n3
        chain.append(await nodes.create(Node(parent=Ref(chain[-1]))))
    check_denies = Applying.check_denies

    async def moving_n1(self: Applying) -> None:  # another writer, between the plan and the delete
        monkeypatch.setattr(Applying, "check_denies", check_denies)
        await nodes.update(chain[1].id, Node.parent.set(Ref(other)))
        await check_denies(self)

    monkeypatch.setattr(Applying, "check_denies", moving_n1)
    await nodes.delete(root.id, atomic=False)
    assert [await nodes.get(node.id) is not None for node in chain] == [False, True, True, True]


class Patron(bsonic.Model, collection="dr_patrons"):
    name: Attr[str] = field(default="")


class Work(bsonic.Model, collection="dr_works"):
    author: Attr[Ref[Patron] | None] = field(default=None, on_delete="cascade")
    editor: Attr[Ref[Patron] | None] = field(default=None, on_delete="cascade")
    steward: Attr[Ref[Steward] | None] = field(default=None, on_delete="cascade")


# Declared after Work: the rules of a Work (Remark.work) come before the cascade of a Steward's at the
# level below a Patron, so that the cascade deletes the Work after its rules were held back.
class Steward(bsonic.Model, collection="dr_stewards"):
    patron: Attr[Ref[Patron] | None] = field(default=None, on_delete="cascade")


class Remark(bsonic.Model, collection="dr_remarks"):
    work: Attr[Ref[Work] | None] = field(default=None, on_delete="nullify")


class Chapter(bsonic.Model, collection="dr_chapters"):
    work: Attr[Ref[Work] | None] = field(default=None, on_delete="cascade")


class Footnote(bsonic.Model, collection="dr_footnotes"):
    chapter: Attr[Ref[Chapter] | None] = field(default=None, on_delete="nullify")


async def test_atomic_false_applies_the_rules_of_a_document_one_cascade_kept_and_another_deleted(
    ready: bsonic.Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    ada = await ready.model(Patron).create(Patron(name="Ada"))
    works = ready.model(Work)
    work = await works.create(Work(author=Ref(ada), editor=Ref(ada)))
    remark = await ready.model(Remark).create(Remark(work=Ref(work)))
    check_denies = Applying.check_denies

    async def changing_the_author(self: Applying) -> None:  # the author rule keeps it, the editor rule deletes it
        monkeypatch.setattr(Applying, "check_denies", check_denies)
        await works.update(work.id, Work.author.set(None))
        await check_denies(self)

    monkeypatch.setattr(Applying, "check_denies", changing_the_author)
    await ready.model(Patron).delete(ada.id, atomic=False)
    assert await works.get(work.id) is None
    assert (await ready.model(Remark).get_or_raise(remark.id)).work is None


async def test_atomic_false_applies_the_rules_of_a_document_a_cascade_kept_and_one_further_down_deleted(
    ready: bsonic.Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    ada = await ready.model(Patron).create(Patron(name="Ada"))
    steward = await ready.model(Steward).create(Steward(patron=Ref(ada)))
    works = ready.model(Work)
    work = await works.create(Work(author=Ref(ada), steward=Ref(steward)))
    remark = await ready.model(Remark).create(Remark(work=Ref(work)))
    chapter = await ready.model(Chapter).create(Chapter(work=Ref(work)))  # a cascade that waits for the Work
    footnote = await ready.model(Footnote).create(Footnote(chapter=Ref(chapter)))
    check_denies = Applying.check_denies

    async def changing_the_author(self: Applying) -> None:  # the author rule keeps it, the steward's deletes it
        monkeypatch.setattr(Applying, "check_denies", check_denies)
        await works.update(work.id, Work.author.set(None))
        await check_denies(self)

    monkeypatch.setattr(Applying, "check_denies", changing_the_author)
    await ready.model(Patron).delete(ada.id, atomic=False)
    assert await ready.model(Steward).get(steward.id) is None
    assert await works.get(work.id) is None
    assert (await ready.model(Remark).get_or_raise(remark.id)).work is None
    # The Chapter's cascade, sent once the Work was deleted, deleted it, and its rules applied.
    assert await ready.model(Chapter).get(chapter.id) is None
    assert (await ready.model(Footnote).get_or_raise(footnote.id)).chapter is None


async def test_a_standalone_server_refuses_rules_that_need_a_transaction(ready: bsonic.Client, topology: str) -> None:
    if topology != "standalone":
        pytest.skip("only a standalone server refuses transactions")
    shelved = await Shelved(ready).make()
    with pytest.raises(bsonic.UnsupportedTopologyError, match=r"delete\(\) of an Author: .* atomic=False"):
        await shelved.author.delete()
    assert getattr(shelved.author, "events", []) == []  # refused before its hooks ran
    await shelved.untouched()


async def test_an_aborted_session_transaction_takes_the_rules_back_with_it(library: bsonic.Client) -> None:
    shelved = await Shelved(library).make()

    class AbortError(Exception):
        pass

    async def work(session: bsonic.Session) -> None:
        await session.model(Author).delete(shelved.author.id)
        assert await session.model(Book).find(Book.author == shelved.author.id).count() == 0  # it sees them
        raise AbortError

    with pytest.raises(AbortError):
        await library.run_transaction(work)
    await shelved.untouched()


type SessionDelete = Callable[[bsonic.Session, Author], Awaitable[Any]]


async def session_by_instance(session: bsonic.Session, author: Author) -> Any:
    return await session.model(Author).delete(author)


async def session_by_id_not_returning(session: bsonic.Session, author: Author) -> Any:
    return await session.model(Author).delete(author.id, returning=False)


async def session_by_filter(session: bsonic.Session, author: Author) -> Any:
    return await session.model(Author).delete_many(Author.name == author.name)


async def session_by_find_one_and_delete(session: bsonic.Session, author: Author) -> Any:
    return await session.model(Author).find_one_and_delete(Author.name == author.name)


SESSION_DELETES: list[SessionDelete] = [
    session_by_instance,
    session_by_id_not_returning,
    session_by_filter,
    session_by_find_one_and_delete,
]


@pytest.mark.parametrize("delete", SESSION_DELETES, ids=[delete.__name__ for delete in SESSION_DELETES])
async def test_a_deny_caught_in_a_session_transaction_sends_nothing_and_its_commit_deletes_nothing(
    library: bsonic.Client, delete: SessionDelete
) -> None:
    shelved = await Shelved(library).make()
    await library.model(Prize).create(Prize(author=Ref(shelved.author)))
    await library.model(Loan).create(Loan(book=Ref(shelved.second)))  # and one reached through the cascade

    async def work(session: bsonic.Session) -> None:
        with bsonic.collect() as seen, pytest.raises(bsonic.ReferencedError, match="so nothing was deleted"):
            await delete(session, shelved.author)
        writes = {"delete", "update", "findAndModify"}
        assert [record.command for record in seen.records if record.command in writes] == []
        # The application catches it and goes on: what it commits holds none of the delete.
        await session.model(Author).update(shelved.other.id, Author.name.set("Bea"))

    await library.run_transaction(work)
    await shelved.untouched()
    assert (await library.model(Author).get_or_raise(shelved.other.id)).name == "Bea"


async def test_a_session_transaction_that_removed_the_denied_reference_before_may_delete(
    library: bsonic.Client,
) -> None:
    shelved = await Shelved(library).make()
    prize = await library.model(Prize).create(Prize(author=Ref(shelved.author)))

    async def work(session: bsonic.Session) -> None:
        await session.model(Prize).delete(prize)  # its reads see the transaction's writes
        assert await session.model(Author).delete(shelved.author) is not None

    await library.run_transaction(work)
    await shelved.applied()


async def test_a_delete_in_a_session_transaction_of_a_document_gone_is_no_refusal(library: bsonic.Client) -> None:
    shelved = await Shelved(library).make()
    await library.model(Prize).create(Prize(author=Ref(shelved.author)))
    assert await shelved.author.delete(rules=False) is not None  # the prize's reference dangles

    async def work(session: bsonic.Session) -> None:
        assert await session.model(Author).delete(shelved.author.id) is None
        assert await session.model(Author).delete(shelved.author.id, returning=False) is False

    await library.run_transaction(work)


async def test_a_cascade_follows_its_rules_down_to_the_depth_limit(library: bsonic.Client) -> None:
    nodes = library.model(Node)

    async def chain(length: int) -> list[Node]:
        made = [await nodes.create(Node())]
        for _ in range(length):
            made.append(await nodes.create(Node(parent=Ref(made[-1]))))
        return made

    deep = await chain(MAX_DEPTH)  # the root and MAX_DEPTH levels below it
    await deep[0].delete()
    assert await nodes.find(Node.id.is_in([node.id for node in deep])).count() == 0

    deeper = await chain(MAX_DEPTH + 1)
    with pytest.raises(bsonic.ReferencedError, match=rf"goes deeper than {MAX_DEPTH} levels, .* nothing was deleted"):
        await deeper[0].delete()
    assert await nodes.find(Node.id.is_in([node.id for node in deeper])).count() == MAX_DEPTH + 2

    async def work(session: bsonic.Session) -> None:
        with pytest.raises(bsonic.ReferencedError, match=r"nothing was deleted"):
            await session.model(Node).delete(deeper[0].id)

    await library.run_transaction(work)  # caught, and committed: nothing of it was sent
    assert await nodes.find(Node.id.is_in([node.id for node in deeper])).count() == MAX_DEPTH + 2
    await deeper[-1].delete()  # from below, it is in reach
    await deeper[0].delete()
    assert await nodes.find(Node.id.is_in([node.id for node in deeper])).count() == 0


@pytest.mark.parametrize("where", ["atomic=False", "a session's transaction"])
async def test_the_deny_checks_of_a_cascade_past_a_thousand_ids_leave_out_what_it_deletes(
    ready: bsonic.Client, topology: str, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    if where != "atomic=False" and topology == "standalone":
        pytest.skip("a session's transaction needs a replica set or a sharded cluster")
    # Past a thousand ids (here 2), a check reads the ids of the documents that refer, rather than
    # send a $nin of every id the delete deletes: those the cascade deletes do not refuse it.
    monkeypatch.setattr(bsonic._delete_rules, "_CHUNK", 2)
    series, volumes = ready.model(Series), ready.model(Volume)

    async def delete(target: Series) -> None:
        if where == "atomic=False":
            await series.delete(target, atomic=False)
            return

        async def work(session: bsonic.Session) -> None:
            await session.model(Series).delete(target.id)

        await ready.run_transaction(work)

    async def make(owner: Series, count: int) -> list[Volume]:
        made: list[Volume] = []
        for _ in range(count):
            made.append(await volumes.create(Volume(series=Ref(owner), sequel_of=Ref(made[-1]) if made else None)))
        return made

    one, other = await series.create(Series(name="one")), await series.create(Series(name="other"))
    await make(one, 7)
    kept = await make(other, 2)
    await delete(one)  # every sequel of its volumes is one of them
    assert await series.get(one.id) is None
    assert await volumes.find().count() == 2

    third = await series.create(Series(name="third"))
    mine = await make(third, 7)
    await volumes.create(Volume(series=Ref(other), sequel_of=Ref(mine[4])))  # another series' sequel
    with pytest.raises(bsonic.ReferencedError, match=r"Volume.sequel_of refers to a Volume that it deletes in cascade"):
        await delete(third)
    assert await series.get(third.id) is not None  # nothing was deleted
    assert await volumes.find().count() == len(kept) + 7 + 1


@pytest.mark.parametrize("atomic", [True, False])
async def test_a_cascade_in_a_cycle_deletes_each_document_once(library: bsonic.Client, atomic: bool) -> None:
    nodes = library.model(Node)
    first = await nodes.create(Node())
    second = await nodes.create(Node(parent=Ref(first)))
    third = await nodes.create(Node(parent=Ref(second)))
    await nodes.update(first, Node.parent.set(Ref(third)))  # first <- second <- third <- first
    alone = await nodes.create(Node())
    await nodes.update(alone, Node.parent.set(Ref(alone)))  # its own parent
    await nodes.delete(first.id, atomic=atomic)
    assert await nodes.find(Node.id.is_in([first.id, second.id, third.id])).count() == 0
    await nodes.delete(alone.id, atomic=atomic)
    assert await nodes.get(alone.id) is None


async def test_a_delete_whose_cascades_delete_more_than_max_cascade_is_refused(library: bsonic.Client) -> None:
    shelved = await Shelved(library).make()  # its author's delete cascades to two books (whose ids are read)
    too_many = r"its cascades delete more than max_cascade=1 documents .*, so nothing was deleted"
    with pytest.raises(bsonic.ReferencedError, match=too_many):
        await shelved.author.delete(max_cascade=1)
    await shelved.untouched()

    async def work(session: bsonic.Session) -> None:  # the application's: refused before anything is sent
        with pytest.raises(bsonic.ReferencedError, match=too_many):
            await session.model(Author).delete(shelved.author.id, max_cascade=1)

    await library.run_transaction(work)
    await shelved.untouched()
    with pytest.raises(bsonic.TransactionCanceledError) as canceled:
        async with library.transaction() as tx:
            tx.delete(shelved.author, max_cascade=1)
    assert [type(error) for error in canceled.value.errors] == [bsonic.ReferencedError]
    await shelved.untouched()
    with pytest.raises(bsonic.ReferencedError, match=too_many):
        await shelved.author.delete(atomic=False, max_cascade=1)
    await shelved.untouched()
    await shelved.author.delete(max_cascade=2)
    await shelved.applied()

    # A cascade deleted by its filter alone (no rule refers to collars) counts what it deleted.
    dog = await library.model(Dog).create(Dog(name="rex"))
    await library.model(Collar).batch_create([Collar(dog=Ref(dog)), Collar(dog=Ref(dog))])
    with pytest.raises(bsonic.ReferencedError, match=r"max_cascade=1 .* Collar\.dog .* reached 2"):
        await library.model(Pet).delete(dog.id, max_cascade=1)
    assert await library.model(Collar).find(Collar.dog == Ref(dog)).count() == 2
    await library.model(Pet).delete(dog.id, max_cascade=2)
    assert await library.model(Collar).find(Collar.dog == Ref(dog)).count() == 0


async def test_the_rules_of_polymorphic_models_follow_their_entities(library: bsonic.Client) -> None:
    dog = await library.model(Dog).create(Dog(name="rex"))
    cat = await library.model(Cat).create(Cat(name="tom"))
    collar = await library.model(Collar).create(Collar(dog=Ref(dog)))
    await library.model(Pet).delete(cat.id)  # a Cat: no rule refers to it
    assert await library.model(Collar).get(collar.id) is not None
    await library.model(Pet).delete(dog.id)  # by the base's repository: the Dog's rules apply
    assert await library.model(Collar).get(collar.id) is None

    owner = await library.model(Owner).create(Owner(name="ann"))
    signed = await library.model(Signed).create(Signed(owner=Ref(owner)))
    unsigned = await library.model(Unsigned).create(Unsigned(owner=Ref(owner)))
    await owner.delete()
    assert await library.model(Item).get(signed.id) is None  # the subclass's rule
    assert await library.model(Item).get(unsigned.id) is not None  # its base has none: left dangling


async def test_pydantic_models_apply_their_rules(library: bsonic.Client) -> None:
    writers = library.model(Writer)
    ada = await writers.create(Writer(name="ada"))
    bob = await writers.create(Writer(name="bob"))
    post = await library.model(Post).create(Post(writer=Ref(ada), editor=Ref(bob)))
    edited = await library.model(Post).create(Post(writer=Ref(bob), editor=Ref(ada)))
    await ada.delete()
    assert await library.model(Post).get(post.id) is None
    assert (await library.model(Post).get_or_raise(edited.id)).editor is None


async def test_a_model_that_no_rule_refers_to_deletes_with_one_command(library: bsonic.Client) -> None:
    owner = await library.model(Owner).create(Owner(name="x"))
    collar_dog = await library.model(Cat).create(Cat())
    with bsonic.collect() as seen:
        await library.model(Cat).delete(collar_dog)
        await library.model(Item).delete_many(Item.owner == owner.id)
    assert [record.command for record in seen.records] == ["findAndModify", "delete"]


@pytest.mark.parametrize("atomic", [True, False], ids=["atomic", "not_atomic"])
async def test_the_rules_reach_the_documents_a_repository_of_the_application_leaves_out(
    ready: bsonic.Client, topology: str, atomic: bool
) -> None:
    if atomic and topology == "standalone":
        pytest.skip("delete rules run in a transaction, which needs a replica set or a sharded cluster")
    cards = ready.model(Card)
    assert isinstance(cards, CardRepository)

    async def made() -> tuple[Board, Card, Card, Sticker]:
        board = await ready.model(Board).create(Board())
        live = await cards.create(Card(board=Ref(board)))
        archived = await cards.create(Card(board=Ref(board), archived=True))
        sticker = await ready.model(Sticker).create(Sticker(card=Ref(archived)))
        assert await cards.find(Card.board == board.id).count() == 1  # the repository leaves one out
        return board, live, archived, sticker

    async def deleted(live: Card, archived: Card, sticker: Sticker) -> None:
        assert not await cards.exists(live.id)
        assert not await cards.exists(archived.id)
        assert (await ready.model(Sticker).get_or_raise(sticker.id)).card is None

    board, live, archived, sticker = await made()  # a cascade reads the ids of the cards: every card
    await ready.model(Board).delete(board, atomic=atomic)
    await deleted(live, archived, sticker)
    board, live, archived, sticker = await made()  # delete_many() deletes every card, and reads them all
    assert await cards.delete_many(Card.board == board.id, atomic=atomic) == 2
    await deleted(live, archived, sticker)
    if atomic:
        board, live, archived, sticker = await made()
        async with ready.transaction() as tx:
            tx.delete_many(Card.board == board.id)
        await deleted(live, archived, sticker)
    board = await ready.model(Board).create(Board())
    await ready.model(Pin).create(Pin(board=Ref(board), archived=True))
    with pytest.raises(bsonic.ReferencedError, match=r"Pin\.board refers to it"):  # archived, and still held
        await ready.model(Board).delete(board, atomic=atomic)
    assert await ready.model(Board).exists(board.id)
