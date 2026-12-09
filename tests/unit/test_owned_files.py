"""Fields whose documents own GridFS files (``field(owns_files=...)``, ADR 0058): declarations and refusals."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

import pytest

import bsonic
from bsonic import Attr, Ref, field
from bsonic._delete_rules import Applying, describe, rules_for
from bsonic.testing import memory_client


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
