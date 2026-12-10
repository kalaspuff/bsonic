"""GridFS files that documents own (``field(owns_files=...)``, ADR 0058): every delete deletes them once applied."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Annotated, Any

import pytest

import bsonic
from bsonic import Attr, Ref, field
from bsonic._delete_rules import Applying
from bsonic.gridfs import GridFSBucket
from bsonic.testing import capture_events


class Avatar(bsonic.Model, collection="of_avatars"):
    name: Attr[str] = field(default="")
    file_id: Attr[bsonic.ObjectId | None] = field(default=None, owns_files="of_images")
    thumbnails: Attr[list[bsonic.ObjectId]] = field(default_factory=list, owns_files="of_images")


class Folder(bsonic.Model, collection="of_folders"):
    name: Attr[str] = field(default="")


class Attachment(bsonic.Model, collection="of_attachments"):
    folder: Attr[Ref[Folder]] = field(on_delete="cascade", index=True)
    file_id: Attr[bsonic.ObjectId] = field(owns_files="of_attachments")


class Note(bsonic.Model, collection="of_notes"):
    """A level below the attachments: their notes, with files of a bucket of str ids."""

    attachment: Attr[Ref[Attachment]] = field(on_delete="cascade", index=True)
    file_name: Attr[str | None] = field(default=None, owns_files="of_notes")


class Lock(bsonic.Model, collection="of_locks"):
    folder: Attr[Ref[Folder]] = field(on_delete="deny", index=True)


class Media(bsonic.Model, collection="of_media"):
    title: Attr[str] = field(default="")


class Video(Media, entity="video"):
    clip: Attr[uuid.UUID] = field(owns_files="of_clips")


class Playlist(bsonic.Model, collection="of_playlists"):
    name: Attr[str] = field(default="")


class Track(bsonic.Model, collection="of_tracks"):
    playlist: Attr[Ref[Playlist] | None] = field(default=None, on_delete="cascade", index=True)
    title: Attr[str] = field(default="")


class Recording(Track, entity="recording"):
    sound: Attr[bsonic.ObjectId] = field(owns_files="of_sounds")


class Sample(Track, entity="sample"):
    """Names a file of the bucket that a Recording owns, under the same name: a delete of it keeps the file."""

    sound: Attr[bsonic.ObjectId]


class Stem(Track):
    """Owns files without an entity of its own: its documents are stored without the type attribute."""

    stem: Attr[bsonic.ObjectId | None] = field(default=None, owns_files="of_sounds")


class Remix(Stem, entity="remix"):
    pass


class Scan(bsonic.PydanticModel, collection="of_scans"):
    pages: Annotated[list[bsonic.ObjectId], bsonic.OwnsFiles("of_scans")] = []  # noqa: RUF012 (pydantic copies it)


MODELS = (Avatar, Folder, Attachment, Note, Lock, Media, Playlist, Track, Scan)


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
    for bucket in ("of_images", "of_attachments", "of_notes", "of_clips", "of_sounds", "of_scans"):
        await models.gridfs(bucket, id_type=object).ensure_indexes()
    return models


@pytest.fixture
async def library(ready: bsonic.Client, replicated: None) -> bsonic.Client:
    return ready


async def stored(bucket: GridFSBucket[Any]) -> list[str]:
    """The names of the files of ``bucket``, sorted, and checks that no chunk is left without its file."""
    files = sorted([file.filename or "" async for file in bucket.find()])
    assert await bucket.chunks.count_documents({}) == len(files)  # one chunk each
    return files


async def avatar(client: bsonic.Client, name: str) -> Avatar:
    images = client.gridfs("of_images")
    file_id = await images.upload(f"{name}.png", b"png")
    thumbnail = await images.upload(f"{name}-small.png", b"png")
    return await client.model(Avatar).create(Avatar(name=name, file_id=file_id, thumbnails=[thumbnail]))


type Delete = Callable[[bsonic.Client, Avatar], Awaitable[Any]]


async def by_instance(client: bsonic.Client, avatar: Avatar) -> Any:
    assert await avatar.delete() is not None


async def by_id(client: bsonic.Client, avatar: Avatar) -> Any:
    deleted = await client.model(Avatar).delete(avatar.id)
    assert deleted is not None
    assert deleted.file_id == avatar.file_id  # the whole document, as without files


async def by_id_not_returning(client: bsonic.Client, avatar: Avatar) -> Any:
    assert await client.model(Avatar).delete(avatar.id, returning=False) is True


async def by_filter(client: bsonic.Client, avatar: Avatar) -> Any:
    assert await client.model(Avatar).delete_many(Avatar.name == avatar.name) == 1


async def by_query(client: bsonic.Client, avatar: Avatar) -> Any:
    assert await client.model(Avatar).find(Avatar.name == avatar.name).delete() == 1


async def by_find_one_and_delete(client: bsonic.Client, avatar: Avatar) -> Any:
    assert await client.model(Avatar).find_one_and_delete(Avatar.name == avatar.name) is not None


async def not_atomic(client: bsonic.Client, avatar: Avatar) -> Any:
    assert await client.model(Avatar).delete_many(Avatar.name == avatar.name, atomic=False) == 1


async def in_a_transaction(client: bsonic.Client, avatar: Avatar) -> Any:
    async with client.transaction() as tx:
        tx.delete(avatar)


async def in_a_transaction_by_filter(client: bsonic.Client, avatar: Avatar) -> Any:
    async with client.transaction() as tx:
        tx.delete_many(Avatar.name == avatar.name)


async def in_a_session_transaction(client: bsonic.Client, avatar: Avatar) -> Any:
    async def work(session: bsonic.Session) -> Any:
        assert await session.model(Avatar).delete(avatar.id, returning=False) is True
        assert len(await stored(client.gridfs("of_images"))) == 4  # not before the commit

    await client.run_transaction(work)


async def in_a_session_transaction_by_filter(client: bsonic.Client, avatar: Avatar) -> Any:
    async def work(session: bsonic.Session) -> Any:
        return await session.model(Avatar).delete_many(Avatar.name == avatar.name)

    await client.run_transaction(work)


async def in_a_session_transaction_find_one_and_delete(client: bsonic.Client, avatar: Avatar) -> Any:
    async def work(session: bsonic.Session) -> Any:
        return await session.model(Avatar).find_one_and_delete(Avatar.name == avatar.name)

    await client.run_transaction(work)


async def in_a_transaction_committed_by_hand(client: bsonic.Client, avatar: Avatar) -> Any:
    async with client.start_session() as session:
        await session.start_transaction()
        await session.model(Avatar).delete(avatar)
        assert len(await stored(client.gridfs("of_images"))) == 4  # not before the commit
        await session.commit_transaction()


#: The deletes that need no transaction (a standalone server takes them).
DELETES: list[Delete] = [
    by_instance,
    by_id,
    by_id_not_returning,
    by_filter,
    by_query,
    by_find_one_and_delete,
    not_atomic,
]

#: Those in a transaction.
TRANSACTION_DELETES: list[Delete] = [
    in_a_transaction,
    in_a_transaction_by_filter,
    in_a_session_transaction,
    in_a_session_transaction_by_filter,
    in_a_session_transaction_find_one_and_delete,
    in_a_transaction_committed_by_hand,
]


@pytest.mark.parametrize("delete", DELETES, ids=[delete.__name__ for delete in DELETES])
async def test_every_delete_deletes_the_files_its_document_owns(ready: bsonic.Client, delete: Delete) -> None:
    deleted = await avatar(ready, "ada")
    await avatar(ready, "bob")
    with bsonic.collect() as seen:
        await delete(ready, deleted)
    assert await stored(ready.gridfs("of_images")) == ["bob-small.png", "bob.png"]
    # The document's delete, then the files of the bucket: their files documents and their chunks.
    commands = [record.command for record in seen.records]
    assert "commitTransaction" not in commands  # files alone need no transaction
    assert commands[-2:] == ["delete", "delete"]


@pytest.mark.parametrize("delete", TRANSACTION_DELETES, ids=[delete.__name__ for delete in TRANSACTION_DELETES])
async def test_a_delete_in_a_transaction_deletes_the_files_once_it_commits(
    library: bsonic.Client, delete: Delete
) -> None:
    deleted = await avatar(library, "ada")
    await avatar(library, "bob")
    await delete(library, deleted)
    assert await library.model(Avatar).get(deleted.id) is None
    assert await stored(library.gridfs("of_images")) == ["bob-small.png", "bob.png"]


async def test_an_aborted_transaction_keeps_the_files(library: bsonic.Client) -> None:
    deleted = await avatar(library, "ada")

    class AbortError(Exception):
        pass

    async def work(session: bsonic.Session) -> None:
        await session.model(Avatar).delete(deleted.id)
        raise AbortError

    with pytest.raises(AbortError):
        await library.run_transaction(work)
    async with library.start_session() as session:
        await session.start_transaction()
        await session.model(Avatar).delete(deleted.id)
        await session.abort_transaction()
        await session.start_transaction()  # the next transaction does not delete them either
        await session.model(Avatar).update(deleted.id, Avatar.name.set("Ada"))
        await session.commit_transaction()
    assert await stored(library.gridfs("of_images")) == ["ada-small.png", "ada.png"]


async def test_rules_false_leaves_the_files(ready: bsonic.Client) -> None:
    deleted = await avatar(ready, "ada")
    assert await ready.model(Avatar).delete(deleted.id, rules=False) is not None
    assert await stored(ready.gridfs("of_images")) == ["ada-small.png", "ada.png"]


async def test_a_batch_refuses_a_delete_of_a_document_that_owns_files(ready: bsonic.Client) -> None:
    deleted = await avatar(ready, "ada")
    with pytest.raises(ValueError, match=r"Avatar.file_id \(owns_files='of_images'\).*leaving the files behind"):
        await ready.model(Avatar).batch_delete([deleted])
    await ready.model(Avatar).batch_delete([deleted], rules=False)
    assert await stored(ready.gridfs("of_images")) == ["ada-small.png", "ada.png"]


async def test_a_file_gone_already_and_a_document_without_files_are_no_error(ready: bsonic.Client) -> None:
    deleted = await avatar(ready, "ada")
    assert deleted.file_id is not None
    await ready.gridfs("of_images").delete(deleted.file_id)
    await deleted.delete()
    bare = await ready.model(Avatar).create(Avatar(name="bare"))
    await bare.delete()
    assert await stored(ready.gridfs("of_images")) == []


class Folders:
    """A folder of two attachments, one with a note, and another folder's attachment."""

    def __init__(self, client: bsonic.Client) -> None:
        self.client = client

    async def make(self) -> Folders:
        client = self.client
        attachments, notes = client.gridfs("of_attachments"), client.gridfs("of_notes", id_type=str)
        self.folder = await client.model(Folder).create(Folder(name="Q4"))
        self.other = await client.model(Folder).create(Folder(name="Q3"))
        self.first = await client.model(Attachment).create(
            Attachment(folder=Ref(self.folder), file_id=await attachments.upload("report.pdf", b"pdf"))
        )
        self.second = await client.model(Attachment).create(
            Attachment(folder=Ref(self.folder), file_id=await attachments.upload("slides.pdf", b"pdf"))
        )
        self.kept = await client.model(Attachment).create(
            Attachment(folder=Ref(self.other), file_id=await attachments.upload("kept.pdf", b"pdf"))
        )
        await notes.upload("note.txt", b"txt", id="note-1")
        await client.model(Note).create(Note(attachment=Ref(self.first), file_name="note-1"))
        return self

    async def deleted(self) -> None:
        assert await stored(self.client.gridfs("of_attachments")) == ["kept.pdf"]
        assert await stored(self.client.gridfs("of_notes", id_type=str)) == []

    async def untouched(self) -> None:
        assert await stored(self.client.gridfs("of_attachments")) == ["kept.pdf", "report.pdf", "slides.pdf"]
        assert await stored(self.client.gridfs("of_notes", id_type=str)) == ["note.txt"]


@pytest.mark.parametrize("atomic", [True, False], ids=["atomic", "not_atomic"])
async def test_a_cascade_deletes_the_files_of_the_documents_it_deletes(library: bsonic.Client, atomic: bool) -> None:
    folders = await Folders(library).make()
    with bsonic.collect() as seen:
        await folders.folder.delete(atomic=atomic)
    await folders.deleted()
    assert await library.model(Attachment).get(folders.kept.id) is not None
    # The cascade reads the ids of the documents it deletes with those of their files, in one read.
    reads = [record for record in seen.records if record.command == "find"]
    assert [record.collection for record in reads if record.collection != "of_folders"][:2] == [
        library.model(Attachment).collection.name,
        library.model(Note).collection.name,
    ]


async def test_a_cascade_deletes_the_files_in_the_applications_transaction_once_it_commits(
    library: bsonic.Client,
) -> None:
    folders = await Folders(library).make()

    async def work(session: bsonic.Session) -> None:
        await session.model(Folder).delete(folders.folder.id)
        await folders.untouched()

    await library.run_transaction(work)
    await folders.deleted()


async def test_a_refused_cascade_keeps_the_files(library: bsonic.Client) -> None:
    folders = await Folders(library).make()
    await library.model(Lock).create(Lock(folder=Ref(folders.folder)))
    with pytest.raises(bsonic.ReferencedError):
        await folders.folder.delete()
    with pytest.raises(bsonic.ReferencedError):
        await folders.folder.delete(atomic=False)
    await folders.untouched()


async def test_atomic_false_deletes_only_the_files_of_the_documents_its_cascade_deleted(
    ready: bsonic.Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    folders = await Folders(ready).make()
    check_denies = Applying.check_denies

    async def moving_an_attachment(self: Applying) -> None:  # another writer, between the plan and the delete
        monkeypatch.setattr(Applying, "check_denies", check_denies)
        await ready.model(Attachment).update(folders.second.id, Attachment.folder.set(Ref(folders.other)))
        await check_denies(self)

    monkeypatch.setattr(Applying, "check_denies", moving_an_attachment)
    await folders.folder.delete(atomic=False)
    assert await ready.model(Attachment).get(folders.second.id) is not None  # kept, and its file too
    assert await stored(ready.gridfs("of_attachments")) == ["kept.pdf", "slides.pdf"]
    assert await stored(ready.gridfs("of_notes", id_type=str)) == []


async def test_a_file_that_cannot_be_deleted_is_left_behind_with_an_event(
    ready: bsonic.Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    deleted = await avatar(ready, "ada")

    async def failing(self: GridFSBucket[Any], ids: list[Any]) -> None:
        raise bsonic.BsonicError("the bucket is unreachable")

    monkeypatch.setattr(GridFSBucket, "_delete_ids", failing)
    with capture_events(ready, "gridfs.*") as events:
        assert await deleted.delete() is not None  # the delete was applied: no error
    assert await ready.model(Avatar).get(deleted.id) is None
    assert await stored(ready.gridfs("of_images")) == ["ada-small.png", "ada.png"]
    [event] = events
    assert event.kind == bsonic.EventKind.GRIDFS_FILES_LEFT
    assert event.level == "warning"
    database = ready.model(Avatar).collection.database.name
    assert dict(event.fields) == {
        "model": "Avatar",
        "database": database,
        "bucket": "of_images",
        "files": 2,
        "error": "BsonicError",
    }
    assert str(deleted.file_id) not in event.message  # never the ids


async def test_the_files_of_a_polymorphic_models_entities_are_deleted_through_its_base(ready: bsonic.Client) -> None:
    clips = ready.gridfs("of_clips", id_type=uuid.UUID)
    clip = uuid.uuid4()
    await clips.upload("clip.mp4", b"mp4", id=clip)
    await ready.model(Video).create(Video(title="intro", clip=clip))
    await ready.model(Media).create(Media(title="plain"))
    assert await ready.model(Media).delete_many(Media.title.is_in(["intro", "plain"])) == 2
    assert await stored(clips) == []


@pytest.mark.parametrize("how", ["delete_many", "by_id", "query", "find_one_and_delete", "cascade", "not_atomic"])
async def test_a_delete_through_the_base_deletes_the_files_of_the_subclass_that_owns_them_only(
    ready: bsonic.Client, how: str, topology: str
) -> None:
    if how == "cascade" and topology == "standalone":
        pytest.skip("delete rules run in a transaction, which needs a replica set or a sharded cluster")
    sounds = ready.gridfs("of_sounds")
    sound = await sounds.upload("sound.wav", b"wav")
    playlist = await ready.model(Playlist).create(Playlist(name="mix"))
    await ready.model(Recording).create(Recording(title="take", sound=sound))
    sample = await ready.model(Sample).create(Sample(title="loop", sound=sound, playlist=Ref(playlist)))
    tracks = ready.model(Track)
    if how == "delete_many":
        assert await tracks.delete_many(Track.title == "loop") == 1
    elif how == "by_id":
        assert await tracks.delete(sample.id, returning=False) is True
    elif how == "query":
        assert await tracks.find(Track.title == "loop").delete() == 1
    elif how == "find_one_and_delete":
        assert await tracks.find_one_and_delete(Track.title == "loop") is not None
    elif how == "cascade":
        await playlist.delete()
    else:
        assert await tracks.delete_many(Track.title == "loop", atomic=False) == 1
    assert await tracks.find(Track.title == "loop").count() == 0
    assert await stored(sounds) == ["sound.wav"]  # the Recording's, which a Sample only names
    assert await tracks.delete_many(Track.title == "take") == 1
    assert await stored(sounds) == []


async def test_a_subclass_without_an_entity_deletes_the_files_of_its_documents_through_the_base(
    ready: bsonic.Client,
) -> None:
    sounds = ready.gridfs("of_sounds")
    plain, remixed = await sounds.upload("stem.wav", b"wav"), await sounds.upload("remix.wav", b"wav")
    await ready.model(Stem).create(Stem(title="stem", stem=plain))
    await ready.model(Remix).create(Remix(title="remix", stem=remixed))
    tracks = ready.model(Track)
    assert await tracks.delete_many(Track.title == "stem") == 1
    assert await stored(sounds) == ["remix.wav"]
    assert await tracks.delete_many(Track.title == "remix") == 1
    assert await stored(sounds) == []


async def test_pydantic_models_delete_the_files_they_own(ready: bsonic.Client) -> None:
    scans = ready.gridfs("of_scans")
    pages = [await scans.upload(f"page-{page}.png", b"png") for page in range(3)]
    scan = await ready.model(Scan).create(Scan(pages=pages))
    await scan.delete()
    assert await stored(scans) == []
