"""Fields whose documents own GridFS files (``field(owns_files=...)``, ADR 0058): declarations and refusals."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime
from typing import Annotated, Any

import pytest

import bsonic
import bsonic.testing
from bsonic import Attr, Ref, field
from bsonic._delete_rules import Applying, describe, rules_for
from bsonic.testing import memory_client
from tests.waiting import fault_taken


class Photo(bsonic.Model, collection="uof_photos"):
    file_id: Attr[bsonic.ObjectId] = field(owns_files="photos")
    versions: Attr[tuple[str | None, ...]] = field(default=(), owns_files="photo_versions")
    backup: Attr[uuid.UUID | None] = field(default=None, owns_files="backups")
    pages: Attr[frozenset[int]] = field(default=frozenset(), owns_files="pages")


def test_the_fields_that_own_files_are_rules_of_their_model() -> None:
    owned = [rule for rule in rules_for(Photo) if rule.action == "files"]
    assert [(rule.field, rule.stored, rule.bucket, rule.many) for rule in owned] == [
        ("file_id", "file_id", "photos", False),
        ("versions", "versions", "photo_versions", True),
        ("backup", "backup", "backups", False),
        ("pages", "pages", "pages", True),
    ]
    assert describe(owned[:1]) == "Photo.file_id (owns_files='photos') names files that its delete deletes"


def test_schema_of_shows_the_bucket() -> None:
    schema = bsonic.schema_of(Photo)
    assert schema.fields["file_id"].owns_files == "photos"
    assert schema.fields["id"].owns_files is None
    assert "owns_files='photos'" in str(schema)


@pytest.mark.parametrize(
    ("bucket", "error"),
    [(1, TypeError), ("", ValueError), ("a$b", ValueError), ("system.x", ValueError), ("a\0b", ValueError)],
)
def test_a_name_that_names_no_bucket_is_refused(bucket: object, error: type[Exception]) -> None:
    with pytest.raises(error, match="owns_files= takes the logical name of a GridFS bucket"):
        field(owns_files=bucket)  # pyright: ignore[reportArgumentType]
    with pytest.raises(error, match=r"bsonic.OwnsFiles\(\) takes the logical name of a GridFS bucket"):
        bsonic.OwnsFiles(bucket)  # pyright: ignore[reportArgumentType]


def test_a_field_of_other_values_is_refused() -> None:
    with pytest.raises(TypeError, match=r"Sized.size: owns_files= is for a field of GridFS file ids .* size is float"):

        class Sized(bsonic.Model, collection="uof_sized"):
            size: Attr[float] = field(owns_files="files")

    with pytest.raises(TypeError, match=r"Mapped.files: owns_files= is for a field .* files is dict\[str, str\]"):

        class Mapped(bsonic.Model, collection="uof_mapped"):
            files: Attr[dict[str, str]] = field(default_factory=dict, owns_files="files")

    class Target(bsonic.Model, collection="uof_targets"):
        pass

    with pytest.raises(TypeError, match=r"Linked.target: owns_files= is for a field .* target is Ref\[Target\]"):

        class Linked(bsonic.Model, collection="uof_linked"):
            target: Attr[Ref[Target]] = field(owns_files="files")


def test_a_field_with_a_codec_is_refused() -> None:
    class Wrapped:
        def __init__(self, value: str) -> None:
            self.value = value

    class WrappedCodec(bsonic.Codec[Wrapped]):
        python_type = Wrapped
        bson_types = frozenset({"string"})

        def encode(self, value: Wrapped) -> str:
            return value.value

        def decode(self, value: object) -> Wrapped:
            assert isinstance(value, str)
            return Wrapped(value)

    with pytest.raises(TypeError, match=r"Coded.file: owns_files= reads the file ids as the field stores them"):

        class Coded(bsonic.Model, collection="uof_coded"):
            file: Attr[str] = field(owns_files="files", codec=WrappedCodec())  # pyright: ignore[reportArgumentType]


def test_an_embedded_document_is_refused() -> None:
    with pytest.raises(TypeError, match=r"Part.file_id: owns_files= .* Part is an embedded document"):

        class Part(bsonic.Document):
            file_id: Attr[bsonic.ObjectId] = field(owns_files="files")


def test_a_subclass_keeps_the_bucket_of_its_base() -> None:
    class Base(bsonic.Model, collection="uof_bases"):
        file_id: Attr[bsonic.ObjectId | None] = field(default=None, owns_files="files")

    with pytest.raises(TypeError, match=r"Moved.file_id: Base.file_id declares owns_files='files'.*keeps it"):

        class Moved(Base, entity="moved"):
            file_id: Attr[bsonic.ObjectId | None] = field(default=None, owns_files="other")

    class Kept(Base, entity="kept"):
        file_id: Attr[bsonic.ObjectId | None] = field(default=None, owns_files="files")
        more: Attr[list[bsonic.ObjectId]] = field(default_factory=list, owns_files="more")  # a subclass may add one

    assert [rule.field for rule in rules_for(Base) if rule.action == "files"] == ["file_id", "more"]
    assert [rule.field for rule in rules_for(Kept) if rule.action == "files"] == ["file_id", "more"]


def test_two_entities_that_store_files_of_different_buckets_under_one_name_refuse_a_delete() -> None:
    class Asset(bsonic.Model, collection="uof_assets"):
        pass

    class Image(Asset, entity="image"):
        file: Attr[bsonic.ObjectId | None] = field(default=None, owns_files="images")

    class Sound(Asset, entity="sound"):
        file: Attr[bsonic.ObjectId | None] = field(default=None, owns_files="sounds")

    with pytest.raises(TypeError, match=r"Image.file .* and Sound.file .* under the same name \('file'\)"):
        Applying(bsonic.Client("mongodb://localhost/app"), None, "delete", Asset).owned(Asset)
    assert len(Applying(bsonic.Client("mongodb://localhost/app"), None, "delete", Image).owned(Image)) == 1


def test_views_and_time_series_models_are_refused() -> None:
    with pytest.raises(TypeError, match=r"Shown.file_id: Shown is a view of Photo's collection.*owns_files="):

        class Shown(bsonic.Model, collection="uof_shown", view_on=Photo):
            file_id: Attr[bsonic.ObjectId] = field(owns_files="photos")

    with pytest.raises(TypeError, match=r"Frame.file_id: owns_files= reads the file ids .* time series collection"):

        class Frame(bsonic.Model, collection="uof_frames", timeseries=bsonic.TimeSeries("at", meta_field="camera")):
            at: Attr[datetime]
            camera: Attr[str]
            file_id: Attr[bsonic.ObjectId] = field(owns_files="frames")


def test_pydantic_models_declare_it_with_a_marker() -> None:
    pytest.importorskip("pydantic")

    class Scan(bsonic.PydanticModel, collection="uof_scans"):
        pages: Annotated[list[bsonic.ObjectId], bsonic.OwnsFiles("scans")] = []  # noqa: RUF012 (pydantic copies it)

    assert bsonic.schema_of(Scan).fields["pages"].owns_files == "scans"
    with pytest.raises(TypeError, match=r"Named.name: bsonic.OwnsFiles is for a field of GridFS file ids"):

        class Named(bsonic.PydanticModel, collection="uof_named"):
            name: Annotated[float, bsonic.OwnsFiles("scans")] = 0.0


async def test_the_bucket_is_the_one_client_gridfs_names() -> None:
    """``collection_prefix`` and ``collection_names`` apply, as to ``client.gridfs(name)``; in the model's database."""
    async with memory_client(collection_prefix="app_") as client:
        photos = client.gridfs("photos")
        assert photos.name == "app_photos"
        photo = await Photo.create(client, file_id=await photos.upload("a.png", b"png"))
        await photo.delete()
        assert [file async for file in photos.find()] == []


class Scanned(bsonic.Model, collection="uof_scanned"):
    name: Attr[str] = field(default="")
    file_id: Attr[bsonic.ObjectId] = field(owns_files="uof_scans")


@pytest.mark.parametrize("cancelled", [False, True])
async def test_a_delete_many_stopped_part_way_deletes_or_reports_the_files_of_what_it_deleted(
    monkeypatch: pytest.MonkeyPatch, cancelled: bool
) -> None:
    from bsonic.repository import Repository
    from bsonic.testing import capture_events

    async with memory_client() as client:
        scans = client.gridfs("uof_scans")
        file_ids = [await scans.upload(f"{n}.png", b"png") for n in range(1500)]
        await client.model(Scanned).batch_create([Scanned(name="x", file_id=file_id) for file_id in file_ids])
        send = Repository._send_delete_many
        calls = 0

        async def failing(self: Repository[Any], *args: Any, **kwargs: Any) -> int:
            nonlocal calls
            calls += 1
            if calls == 2:  # the second chunk of a thousand ids
                raise asyncio.CancelledError if cancelled else RuntimeError("the network went away")
            return await send(self, *args, **kwargs)

        monkeypatch.setattr(Repository, "_send_delete_many", failing)
        with (
            capture_events(client, "gridfs.*") as events,
            pytest.raises(asyncio.CancelledError if cancelled else RuntimeError) as raised,
        ):
            await client.model(Scanned).delete_many(Scanned.name == "x")
        assert await client.model(Scanned).find().count() == 500
        notes = "\n".join(getattr(raised.value, "__notes__", []))
        assert "atomic=False" not in notes
        assert "references" not in notes
        left = [event for event in events if event.kind == "gridfs.files_left"]
        if cancelled:  # nothing is read once cancelled: the files of what it sent are reported left
            assert [event.fields["files"] for event in left] == [1500]
            assert len([file async for file in scans.find()]) == 1500
        else:  # the first thousand were deleted, and their files with them
            assert left == []
            assert len([file async for file in scans.find()]) == 500


@pytest.mark.parametrize("atomic", [True, False])
async def test_a_delete_whose_answer_was_lost_deletes_the_files_once_found_applied(atomic: bool) -> None:
    async with memory_client() as client:
        scans = client.gridfs("uof_scans")
        scanned = await client.model(Scanned).create(Scanned(name="x", file_id=await scans.upload("a.png", b"png")))
        # The delete is applied and its answer lost (every retry's too): the files, which go after
        # it, were not deleted.
        bsonic.testing.inject_fault(client, commands="findAndModify", lose_response=True, times=None)
        with pytest.raises(bsonic.WriteOutcomeUnknownError):
            await scanned.delete(atomic=atomic)
        bsonic.testing.clear_faults(client)
        assert await client.model(Scanned).get(scanned.id) is None
        assert len([file async for file in scans.find()]) == 1
        # The instance's next delete finds it applied, and deletes its files then.
        assert await scanned.delete(atomic=atomic) is None
        assert [file async for file in scans.find()] == []


async def test_a_delete_by_id_not_returning_checks_the_shard_key_as_its_find_and_modify_needs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bsonic.repository import Repository

    checked: list[str] = []
    check = Repository._check_shard_key

    async def recording(self: Repository[Any], *args: Any, **kwargs: Any) -> None:
        checked.append(self.model_class.__name__)
        await check(self, *args, **kwargs)

    monkeypatch.setattr(Repository, "_check_shard_key", recording)
    async with memory_client() as client:
        scan = await client.model(Scanned).create(Scanned(file_id=await client.gridfs("uof_scans").upload("a", b"a")))
        # A model that owns files deletes with findAndModify (to read the files' ids), whose
        # shard key MongoDB 7.0 needs: checked as a delete that returns the document is.
        assert await client.model(Scanned).delete(scan.id, returning=False) is True
    assert checked == ["Scanned"]


@pytest.mark.parametrize(
    "failing", ["the read of what was deleted", "the plan of what was deleted", "a cancellation of the read"]
)
async def test_a_delete_many_that_fails_after_its_chunks_deletes_or_reports_the_files_of_what_it_deleted(
    monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    from bsonic import _delete_rules
    from bsonic.repository import Repository
    from bsonic.testing import capture_events

    async with memory_client() as client:
        scans = client.gridfs("uof_scans")
        file_ids = [await scans.upload(f"{n}.png", b"png") for n in range(3)]
        await client.model(Scanned).batch_create([Scanned(name="y", file_id=file_id) for file_id in file_ids])
        send = Repository._send_delete_many

        async def fewer(self: Repository[Any], *args: Any, **kwargs: Any) -> int:
            return await send(self, *args, **kwargs) - 1  # as if one had changed and been kept

        monkeypatch.setattr(Repository, "_send_delete_many", fewer)
        if failing != "the plan of what was deleted":
            cancelled = failing == "a cancellation of the read"

            async def unread(*args: Any) -> list[Any]:
                raise asyncio.CancelledError if cancelled else RuntimeError("the network went away")

            monkeypatch.setattr(_delete_rules, "_gone", unread)
        else:
            plan = Applying.plan
            calls = 0

            async def unplanned(self: Applying, *args: Any, **kwargs: Any) -> None:
                nonlocal calls
                calls += 1
                if calls == 2:  # the plan of the documents found deleted
                    raise RuntimeError("the network went away")
                await plan(self, *args, **kwargs)

            monkeypatch.setattr(Applying, "plan", unplanned)
        with (
            capture_events(client, "gridfs.*") as events,
            pytest.raises(
                asyncio.CancelledError if failing == "a cancellation of the read" else RuntimeError
            ) as raised,
        ):
            await client.model(Scanned).delete_many(Scanned.name == "y")
        assert await client.model(Scanned).find().count() == 0
        notes = "\n".join(getattr(raised.value, "__notes__", []))
        assert "references" not in notes
        assert "their files were deleted, or a gridfs.files_left event says how many were left" in notes
        left = [event.fields["files"] for event in events if event.kind == "gridfs.files_left"]
        stored = len([file async for file in scans.find()])
        if failing != "the plan of what was deleted":
            assert (left, stored) == ([3], 3)  # not known which were deleted: reported, never deleted
        else:
            assert (left, stored) == ([], 0)


async def test_a_cancellation_of_the_read_after_a_failed_chunk_reports_the_files_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bsonic import _delete_rules
    from bsonic.repository import Repository
    from bsonic.testing import capture_events

    async with memory_client() as client:
        scans = client.gridfs("uof_scans")
        file_ids = [await scans.upload(f"{n}.png", b"png") for n in range(1500)]
        await client.model(Scanned).batch_create([Scanned(name="z", file_id=file_id) for file_id in file_ids])
        send = Repository._send_delete_many
        calls = 0

        async def failing(self: Repository[Any], *args: Any, **kwargs: Any) -> int:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("the network went away")
            return await send(self, *args, **kwargs)

        async def cancelled(*args: Any) -> list[Any]:
            raise asyncio.CancelledError

        monkeypatch.setattr(Repository, "_send_delete_many", failing)
        monkeypatch.setattr(_delete_rules, "_gone", cancelled)
        with capture_events(client, "gridfs.*") as events, pytest.raises(asyncio.CancelledError):
            await client.model(Scanned).delete_many(Scanned.name == "z")
        assert [event.fields["files"] for event in events if event.kind == "gridfs.files_left"] == [1500]


class TwoBuckets(bsonic.Model, collection="uof_two_buckets"):
    image: Attr[bsonic.ObjectId] = field(owns_files="uof_images")
    sound: Attr[bsonic.ObjectId] = field(owns_files="uof_sounds")


async def test_a_cancellation_while_files_are_deleted_reports_every_bucket_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bsonic.gridfs import GridFSBucket
    from bsonic.testing import capture_events

    async with memory_client(collection_prefix="app_") as client:
        images, sounds = client.gridfs("uof_images"), client.gridfs("uof_sounds")
        two = await client.model(TwoBuckets).create(
            TwoBuckets(image=await images.upload("a.png", b"png"), sound=await sounds.upload("a.ogg", b"ogg"))
        )

        async def cancelled(self: GridFSBucket[Any], ids: Any) -> None:
            raise asyncio.CancelledError

        monkeypatch.setattr(GridFSBucket, "_delete_ids", cancelled)
        with capture_events(client, "gridfs.*") as events, pytest.raises(asyncio.CancelledError):
            await client.model(TwoBuckets).delete(two.id)
        left = sorted((event.fields["bucket"], event.fields["files"]) for event in events)
        assert left == [("app_uof_images", 1), ("app_uof_sounds", 1)]  # (as the server names them)


async def test_a_cancellation_after_a_commit_reports_the_files_of_every_delete_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bsonic.gridfs import GridFSBucket
    from bsonic.testing import capture_events

    async with memory_client() as client:
        scans = client.gridfs("uof_scans")
        first = await client.model(Scanned).create(Scanned(file_id=await scans.upload("a.png", b"png")))
        second = await client.model(Scanned).create(Scanned(file_id=await scans.upload("b.png", b"png")))

        async def cancelled(self: GridFSBucket[Any], ids: Any) -> None:
            raise asyncio.CancelledError

        async def work(session: bsonic.Session) -> None:
            await session.model(Scanned).delete(first.id)  # each delete's files wait for the commit
            await session.model(Scanned).delete(second.id)

        monkeypatch.setattr(GridFSBucket, "_delete_ids", cancelled)
        with capture_events(client, "gridfs.*") as events, pytest.raises(asyncio.CancelledError):
            await client.run_transaction(work)
        assert await client.model(Scanned).find().count() == 0  # committed
        assert [event.fields["files"] for event in events] == [1, 1]  # the first's, then the one never run


class Album(bsonic.Model, collection="uof_albums"):
    name: Attr[str] = field(default="")
    cover: Attr[bsonic.ObjectId] = field(owns_files="uof_covers")


class Track(bsonic.Model, collection="uof_tracks"):
    album: Attr[Ref[Album]] = field(on_delete="cascade", index=True)
    audio: Attr[bsonic.ObjectId] = field(owns_files="uof_audio")


async def test_a_cancellation_of_a_delete_many_without_a_transaction_reports_its_cascades_files_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bsonic.gridfs import GridFSBucket
    from bsonic.repository import Repository
    from bsonic.testing import capture_events

    async with memory_client() as client:
        covers, audio = client.gridfs("uof_covers"), client.gridfs("uof_audio")
        album = await client.model(Album).create(Album(name="a", cover=await covers.upload("a.png", b"png")))
        await client.model(Track).create(Track(album=Ref(album), audio=await audio.upload("a.ogg", b"ogg")))
        send = Repository._send_delete_many

        async def fewer(self: Repository[Any], *args: Any, **kwargs: Any) -> int:
            count = await send(self, *args, **kwargs)
            # As if one album had changed and been kept: its rules are planned again for those gone.
            return count - 1 if self.model_class is Album else count

        async def cancelled(self: GridFSBucket[Any], ids: Any) -> None:
            raise asyncio.CancelledError

        monkeypatch.setattr(Repository, "_send_delete_many", fewer)
        monkeypatch.setattr(GridFSBucket, "_delete_ids", cancelled)
        with capture_events(client, "gridfs.*") as events, pytest.raises(asyncio.CancelledError):
            await client.model(Album).delete_many(Album.name == "a", atomic=False)
        left = sorted((event.fields["bucket"], event.fields["files"]) for event in events)
        assert left == [("uof_audio", 1), ("uof_covers", 1)]  # the album's, and its cascade's never deleted


#: The label of a commit whose outcome is unknown; MaxTimeMSExpired (50) with it ends the retries of a commit.
UNKNOWN_COMMIT = "UnknownTransactionCommitResult"
TRANSIENT = "TransientTransactionError"


async def test_a_commit_whose_outcome_stays_unknown_reports_the_files_left() -> None:
    from bsonic.testing import capture_events

    async with memory_client() as client:
        covers = client.gridfs("uof_covers")
        album = await client.model(Album).create(Album(name="a", cover=await covers.upload("a.png", b"png")))
        # The commit is applied and its answer lost (the driver's retry's too), then a commit again
        # ends without saying: the delete is applied, and nothing deleted its files.
        bsonic.testing.inject_fault(client, commands="commitTransaction", lose_response=True, times=2)
        bsonic.testing.inject_fault(client, commands="commitTransaction", error=50, labels=[UNKNOWN_COMMIT])
        with capture_events(client, "gridfs.*") as events, pytest.raises(bsonic.WriteOutcomeUnknownError):
            await album.delete()
        assert await client.model(Album).find().count() == 0
        assert len([file async for file in covers.find()]) == 1
        (left,) = events
        assert left.kind == "gridfs.files_left"
        assert left.fields == {
            "model": "Album",
            "database": "test",
            "bucket": "uof_covers",
            "files": 1,
            "error": "WriteOutcomeUnknownError",
        }
        assert "may have been applied (the outcome of its transaction's commit is unknown)" in left.message


async def test_a_cancelled_commit_reports_the_files_left() -> None:
    from bsonic.testing import capture_events

    async with memory_client() as client:
        covers = client.gridfs("uof_covers")
        await client.model(Album).create(Album(name="a", cover=await covers.upload("a.png", b"png")))
        bsonic.testing.inject_fault(client, commands="commitTransaction", latency=0.5)
        with capture_events(client, "gridfs.*") as events:
            deleting = asyncio.ensure_future(client.model(Album).delete_many(Album.name == "a"))
            await fault_taken(client)  # the commit is sent, and waits
            deleting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await deleting
        assert [(event.fields["files"], event.fields["error"]) for event in events] == [(1, "cancelled")]
        assert "the outcome of its transaction's commit is unknown" in events[0].message


async def test_a_commit_of_the_applications_whose_outcome_stays_unknown_reports_the_files_left() -> None:
    from bsonic.testing import capture_events

    async with memory_client() as client:
        covers = client.gridfs("uof_covers")
        album = await client.model(Album).create(Album(name="a", cover=await covers.upload("a.png", b"png")))
        with capture_events(client, "gridfs.*") as events:
            async with client.start_session() as session:
                await session.start_transaction()
                await session.model(Album).delete(album.id)
                bsonic.testing.inject_fault(client, commands="commitTransaction", error=50, labels=[UNKNOWN_COMMIT])
                with pytest.raises(bsonic.BsonicError) as raised:
                    await session.commit_transaction()
                assert UNKNOWN_COMMIT in raised.value.labels
                assert events == []  # a commit again may still apply it, and delete the files
            # The session ended without one.
        assert [(event.fields["files"], event.fields["error"]) for event in events] == [
            (1, type(raised.value).__name__)
        ]
        assert "the outcome of its transaction's commit is unknown" in events[0].message


async def test_a_commit_again_after_an_unknown_outcome_deletes_the_files() -> None:
    from bsonic.testing import capture_events

    async with memory_client() as client:
        covers = client.gridfs("uof_covers")
        album = await client.model(Album).create(Album(name="a", cover=await covers.upload("a.png", b"png")))
        with capture_events(client, "gridfs.*") as events:
            async with client.start_session() as session:
                await session.start_transaction()
                await session.model(Album).delete(album.id)
                bsonic.testing.inject_fault(client, commands="commitTransaction", error=50, labels=[UNKNOWN_COMMIT])
                with pytest.raises(bsonic.BsonicError):
                    await session.commit_transaction()
                await session.commit_transaction()  # applied now
                await session.start_transaction()  # (what the commit ran is not reported when the next one starts)
                await session.abort_transaction()
        assert events == []
        assert await client.model(Album).find().count() == 0
        assert [file async for file in covers.find()] == []


async def test_a_cancellation_after_mongodb_aborted_the_commit_reports_no_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import bsonic.session
    from bsonic.testing import capture_events

    async with memory_client() as client:
        covers = client.gridfs("uof_covers")
        await client.model(Album).create(Album(name="a", cover=await covers.upload("a.png", b"png")))
        # MongoDB aborts the commit (NoSuchTransaction): nothing was applied, and the cancellation
        # comes while run_transaction() waits to run the transaction again.
        bsonic.testing.inject_fault(client, commands="commitTransaction", error=251, labels=[TRANSIENT])
        monkeypatch.setattr(bsonic.session, "_backoff", lambda attempt: 5.0)
        retrying = asyncio.Event()
        client.on("transaction.retry", lambda event: retrying.set())
        with capture_events(client, "gridfs.*") as events:
            deleting = asyncio.ensure_future(client.model(Album).delete_many(Album.name == "a"))
            async with asyncio.timeout(30):
                await retrying.wait()  # the commit was aborted, and the transaction waits to run again
            deleting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await deleting
        assert events == []
        assert await client.model(Album).find().count() == 1


async def test_a_commit_again_that_mongodb_aborts_settles_an_unknown_outcome() -> None:
    from bsonic.testing import capture_events

    async with memory_client() as client:
        covers = client.gridfs("uof_covers")
        album = await client.model(Album).create(Album(name="a", cover=await covers.upload("a.png", b"png")))
        with capture_events(client, "gridfs.*") as events:
            async with client.start_session() as session:
                await session.start_transaction()
                await session.model(Album).delete(album.id)
                bsonic.testing.inject_fault(client, commands="commitTransaction", error=50, labels=[UNKNOWN_COMMIT])
                with pytest.raises(bsonic.BsonicError):
                    await session.commit_transaction()
                bsonic.testing.inject_fault(client, commands="commitTransaction", error=251, labels=[TRANSIENT])
                with pytest.raises(bsonic.BsonicError) as raised:
                    await session.commit_transaction()
                assert TRANSIENT in raised.value.labels  # aborted: nothing was applied
        assert events == []


class Renamed(bsonic.Model, collection="uof_renamed"):
    """A field of file ids renamed: documents written before store them under the old name."""

    file_id: Attr[bsonic.ObjectId | None] = field(default=None, owns_files="uof_scans", read_names=("file",))
    previews: Attr[list[bsonic.ObjectId]] = field(default_factory=list, owns_files="uof_scans", read_names=("thumbs",))


@pytest.mark.parametrize("how", ["instance", "by_id", "delete_many", "not_atomic"])
async def test_the_files_of_a_document_stored_under_an_old_name_are_deleted(how: str) -> None:
    async with memory_client() as client:
        scans = client.gridfs("uof_scans")
        file_id, preview = await scans.upload("a.png", b"png"), await scans.upload("b.png", b"png")
        renamed = client.model(Renamed)
        await renamed.collection.insert_one({"file": file_id, "thumbs": [preview]})
        (old,) = await renamed.find().all()
        assert (old.file_id, old.previews) == (file_id, [preview])  # as reads take it
        if how == "instance":
            await old.delete()
        elif how == "by_id":
            assert await renamed.delete(old.id, returning=False)
        else:
            assert await renamed.delete_many(Renamed.id == old.id, atomic=how != "not_atomic") == 1
        assert [file async for file in scans.find()] == []
