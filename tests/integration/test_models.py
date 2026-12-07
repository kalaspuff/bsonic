"""Model documents on a real server: what the encoder writes, MongoDB stores, and the plans read back."""

from __future__ import annotations

import enum
import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal, NamedTuple

import pytest
from pydantic import BaseModel

import bsonic
from bsonic import Attr, _core, field


class Tier(enum.StrEnum):
    FREE = "free"
    PAID = "paid"


class Address(bsonic.Document):
    street: Attr[str]
    city: Attr[str] = field(default="Oslo")


class Circle(bsonic.Document):
    kind: Attr[Literal["circle"]] = field(default="circle")
    radius: Attr[float]


class Square(bsonic.Document):
    kind: Attr[Literal["square"]] = field(default="square")
    side: Attr[float]


class Account(bsonic.Model, collection="accounts"):
    email: Attr[str]
    tier: Attr[Tier] = field(default=Tier.FREE)
    balance: Attr[Decimal] = field(default=Decimal("0.00"))
    joined: Attr[datetime] = field(default_factory=lambda: datetime.now(UTC))
    birthday: Attr[date | None] = field(default=None)
    session: Attr[timedelta] = field(default=timedelta(minutes=30))
    key: Attr[uuid.UUID] = field(default_factory=uuid.uuid4)
    address: Attr[Address | None] = field(default=None)
    shapes: Attr[list[Circle | Square]] = field(default_factory=list, discriminator="kind")
    labels: Attr[dict[str, int]] = field(default_factory=dict)
    tags: Attr[set[str]] = field(default_factory=set)


class Sketch(bsonic.Model, collection="sketches"):
    """Its unions have no discriminator=: the members' kind tells them apart (inferred)."""

    main: Attr[Circle | Square | None] = field(default=None)
    shapes: Attr[list[Circle | Square]] = field(default_factory=list)


class Drawing(bsonic.Model, collection="sketches"):
    """Sketch's documents, read with discriminator= named."""

    main: Attr[Circle | Square | None] = field(default=None, discriminator="kind")
    shapes: Attr[list[Circle | Square]] = field(default_factory=list, discriminator="kind")


def account(number: int) -> Account:
    return Account(
        email=f"user{number}@example.com",
        tier=Tier.PAID if number % 2 else Tier.FREE,
        balance=Decimal(number) / 100,
        birthday=date(1990, 1, 1 + number % 28),
        address=Address(street=f"Street {number}"),
        shapes=[Circle(radius=number), Square(side=number)],
        labels={"logins": number},
        tags={"a", f"t{number}"},
    )


async def test_model_documents_round_trip_through_the_server(collection: bsonic.Collection) -> None:
    stored = [account(number) for number in range(250)]
    await collection.insert_many([instance.to_document() for instance in stored])
    plan = Account.__bsonic_plan__
    read: list[Account] = []
    async for batch in collection.find_raw_batches({}, sort={"email": 1}, batch_size=100):
        read.extend(_core.decode_models(plan, batch))
    assert sorted(read, key=lambda instance: instance.email) == sorted(stored, key=lambda instance: instance.email)
    one = await collection.find_one({"_id": {"$eq": stored[3].id}})
    assert one is not None
    assert Account.from_document(one) == stored[3]
    assert one["tier"] == "paid"
    assert one["birthday"] == datetime(1990, 1, 4, tzinfo=UTC)


async def test_documents_that_do_not_fit_are_reported_by_position(collection: bsonic.Collection) -> None:
    await collection.insert_many(
        [
            account(1).to_document(),
            {"_id": bsonic.ObjectId(), "email": 5},
            account(2).to_document(),
        ]
    )
    errors: list[tuple[int, BaseException]] = []
    read = []
    async for batch in collection.find_raw_batches({}, sort={"_id": 1}):
        read.extend(_core.decode_models(Account.__bsonic_plan__, batch, errors=errors))
    assert len(read) == 2
    assert [position for position, _ in errors] == [1]
    error = errors[0][1]
    assert isinstance(error, bsonic.DocumentDecodeError)
    assert [problem.path for problem in error.errors] == ["email"]


async def test_an_inferred_discriminator_reads_and_queries_as_a_named_one(models: bsonic.Client) -> None:
    sketches, drawings = models.model(Sketch), models.model(Drawing)
    made = await sketches.create(Sketch(main=Square(side=3), shapes=[Circle(radius=1), Square(side=2)]))
    await sketches.create(Sketch(main=Circle(radius=5)))
    stored = await sketches.collection.find_one({"_id": made.id})
    assert stored is not None
    assert stored["main"] == {"kind": "square", "side": 3.0}
    assert stored["shapes"] == [{"kind": "circle", "radius": 1.0}, {"kind": "square", "side": 2.0}]
    read = await sketches.get_or_raise(made.id)
    assert read == made
    assert [type(shape) for shape in read.shapes] == [Circle, Square]
    for model, repository in ((Sketch, sketches), (Drawing, drawings)):
        found = await repository.find(model.main == Square(side=3)).all()
        assert [sketch.id for sketch in found] == [made.id]
        assert await repository.find(model.shapes.contains(Circle(radius=1))).count() == 1
        assert await repository.find(bsonic.F("main.kind") == "circle").count() == 1
    read.shapes.append(Circle(radius=4))
    await read.save()
    assert [type(shape) for shape in (await drawings.get_or_raise(made.id)).shapes] == [Circle, Square, Circle]
    await sketches.collection.update_one({"_id": made.id}, {"$set": {"main": {"kind": "hexagon"}}})
    for repository in (sketches, drawings):
        with pytest.raises(bsonic.DocumentDecodeError, match=r"a discriminator value that Circle \| Square does not"):
            await repository.get(made.id)


class Host(bsonic.Model, collection="hosts"):
    name: Attr[str] = field(default="")
    labels: Attr[dict[str, str]] = field(default_factory=dict)
    extra: Attr[dict[str, object]] = field(default_factory=dict)


class PHost(bsonic.PydanticModel, collection="hosts"):
    name: str = ""
    labels: dict[str, str] = {}  # noqa: RUF012 - pydantic copies it


HOSTILE = {"example.com": "a", "$set": "b", "": "c"}  # keys that another writer may store (MongoDB 5.0+)


@pytest.mark.parametrize("model", [Host, PHost])
async def test_a_document_with_keys_of_other_writers_saves_the_fields_it_changes(
    models: bsonic.Client, model: type[Host | PHost]
) -> None:
    repository = models.model(model)
    inserted = await repository.collection.insert_one({"name": "a", "labels": dict(HOSTILE)})
    host = await repository.get_or_raise(inserted.inserted_id)
    assert host.labels == HOSTILE
    host.name = "b"
    await host.save()  # only name is sent: the keys stay as they are, as other writers wrote them
    assert (await host.update(model.name.set("c"))).name == "c"  # type: ignore[attr-defined]
    stored = await repository.collection.find_one({"_id": inserted.inserted_id})
    assert stored is not None
    assert stored["name"] == "c"
    assert stored["labels"] == HOSTILE


@pytest.mark.parametrize("model", [Host, PHost])
async def test_the_keys_of_other_writers_can_be_removed_or_left_when_the_field_changes(
    models: bsonic.Client, model: type[Host | PHost]
) -> None:
    repository = models.model(model)
    inserted = await repository.collection.insert_one({"name": "a", "labels": dict(HOSTILE)})
    host = await repository.get_or_raise(inserted.inserted_id)
    del host.labels["$set"]
    await host.save()
    stored = await repository.collection.find_one({"_id": inserted.inserted_id})
    assert stored is not None
    assert stored["labels"] == {"example.com": "a", "": "c"}
    host.labels = {"ok": "1"}
    await host.save()
    stored = await repository.collection.find_one({"_id": inserted.inserted_id})
    assert stored is not None
    assert stored["labels"] == {"ok": "1"}


@pytest.mark.parametrize("model", [Host, PHost])
async def test_a_new_key_that_mongodb_reads_as_an_operator_or_a_path_is_still_refused(
    models: bsonic.Client, model: type[Host | PHost]
) -> None:
    repository = models.model(model)
    inserted = await repository.collection.insert_one({"name": "a", "labels": {"example.com": "a"}})
    host = await repository.get_or_raise(inserted.inserted_id)
    for key in ("new.dotted", "$new", ""):  # "example.com" itself is stored: only new keys are refused
        host.labels[key] = "x"
        with pytest.raises(bsonic.InvalidDocumentError, match="keys must not"):
            await host.save()
        del host.labels[key]
    host.labels["new"] = "fine"
    await host.save()
    assert (await repository.get_or_raise(inserted.inserted_id)).labels == {"example.com": "a", "new": "fine"}


async def test_put_writes_back_the_keys_that_another_writer_stored(models: bsonic.Client) -> None:
    repository = models.model(Host)
    inserted = await repository.collection.insert_one({"name": "a", "labels": dict(HOSTILE)})
    host = await repository.get_or_raise(inserted.inserted_id)
    host.name = "b"
    await repository.put(host)
    stored = await repository.collection.find_one({"_id": inserted.inserted_id})
    assert stored is not None
    assert stored["name"] == "b"
    assert stored["labels"] == HOSTILE


class Stamped(bsonic.Model, collection="stamped"):
    n: Attr[int] = field(default=0)
    token: Attr[str] = bsonic.version()
    made: Attr[datetime] = bsonic.created_at()


async def test_a_document_stored_before_an_automatic_field_existed_says_so_and_saves(models: bsonic.Client) -> None:
    repository = models.model(Stamped)
    inserted = await repository.collection.insert_one({"n": 1})  # written before token and made were declared
    old = await repository.get_or_raise(inserted.inserted_id)
    with pytest.raises(
        bsonic.FieldNotLoadedError, match=r"Stamped\.token: the stored document has no token.*next write"
    ):
        old.token  # noqa: B018
    with pytest.raises(bsonic.FieldNotLoadedError, match=r"Stamped\.made: .*put\(\) sets it"):
        old.made  # noqa: B018
    assert getattr(old, "made", None) is None  # an AttributeError: getattr() with a default works
    fresh = repository.model_class(n=1)  # an instance that was not written yet keeps the older message
    with pytest.raises(bsonic.FieldNotLoadedError, match=r"Stamped\.token is set when the document is written"):
        fresh.token  # noqa: B018
    old.n = 2
    await old.save()  # the first save of the document sets the version
    assert old.token
    assert (await repository.get_or_raise(inserted.inserted_id)).token == old.token


class Line(bsonic.Document):
    sku: Attr[str]
    qty: Attr[int] = field(default=1)


class Basket(bsonic.Model, collection="baskets"):
    tags: Attr[list[str]] = field(default_factory=list)
    counts: Attr[dict[str, int]] = field(default_factory=dict)
    nested: Attr[dict[str, list[int]]] = field(default_factory=dict)
    flags: Attr[set[str]] = field(default_factory=set)
    lines: Attr[list[Line]] = field(default_factory=list)
    address: Attr[Line | None] = field(default=None)
    owner: Attr[str] = field(default="")


class PLine(BaseModel):
    sku: str
    qty: int = 1


class PBasket(bsonic.PydanticModel, collection="baskets"):
    tags: list[str] = []  # noqa: RUF012 - pydantic copies defaults
    counts: dict[str, int] = {}  # noqa: RUF012
    nested: dict[str, list[int]] = {}  # noqa: RUF012
    flags: set[str] = set()  # noqa: RUF012
    lines: list[PLine] = []  # noqa: RUF012
    owner: str = ""


def _append(basket: Basket | PBasket) -> None:
    basket.tags.append("new")


def _extend(basket: Basket | PBasket) -> None:
    basket.tags.extend(["x", "y"])


def _sort(basket: Basket | PBasket) -> None:
    basket.tags.sort(reverse=True)


def _delete(basket: Basket | PBasket) -> None:
    del basket.tags[0]


def _item(basket: Basket | PBasket) -> None:
    basket.counts["b"] = 9


def _nested(basket: Basket | PBasket) -> None:
    basket.nested["k"].append(4)


def _discard(basket: Basket | PBasket) -> None:
    basket.flags.discard("p")


def _add(basket: Basket | PBasket) -> None:
    basket.flags.add("q")


def _line(basket: Basket | PBasket) -> None:
    basket.lines[0].qty = 7


def _append_line(basket: Basket | PBasket) -> None:
    lines: list[Any] = basket.lines  # Line or PLine, whichever the model holds
    lines.append(type(lines[0])(sku="b"))


@pytest.mark.parametrize("model", [Basket, PBasket])
@pytest.mark.parametrize(
    "edit", [_append, _extend, _sort, _delete, _item, _nested, _discard, _add, _line, _append_line]
)
async def test_an_in_place_edit_of_a_container_is_saved_and_the_instance_matches_what_was_stored(
    models: bsonic.Client, model: type[Basket | PBasket], edit: Callable[[Basket | PBasket], None]
) -> None:
    repository = models.model(model)
    line: Line | PLine = Line(sku="a") if model is Basket else PLine(sku="a")
    made = await repository.create(
        model(tags=["a", "b"], counts={"a": 1}, nested={"k": [1]}, flags={"p"}, lines=[line])  # type: ignore[list-item,arg-type]
    )
    basket = await repository.get_or_raise(made.id)
    edit(basket)
    assert "tags" in bsonic.changed(basket) or bool(bsonic.changed(basket))
    await basket.save()
    assert bsonic.changed(basket) == frozenset()
    assert await repository.get_or_raise(made.id) == basket  # what was stored is what the instance holds


@pytest.mark.parametrize("model", [Basket, PBasket])
async def test_a_default_container_is_not_shared_between_instances(
    models: bsonic.Client, model: type[Basket | PBasket]
) -> None:
    first, second = model(), model()
    first.tags.append("only-first")
    first.counts["a"] = 1
    first.flags.add("f")
    assert second.tags == []
    assert second.counts == {}
    assert second.flags == set()
    stored = await models.model(model).create(first)
    assert (await models.model(model).create(model())).tags == []
    assert stored.tags == ["only-first"]


class Token(bsonic.Model, collection="tokens"):
    value: Attr[uuid.UUID]
    amount: Attr[Decimal] = field(default=Decimal(0))


async def test_a_uuid_is_found_by_its_text_and_decimals_sort_by_value(models: bsonic.Client) -> None:
    repository = models.model(Token)
    ids = [uuid.uuid4() for _ in range(3)]
    for value, amount in zip(ids, ("10", "9.5", "-1"), strict=True):
        await repository.create(Token(value=value, amount=Decimal(amount)))
    found = await repository.find(Token.value == str(ids[1])).one()  # the text form of a UUID is a UUID
    assert found.value == ids[1]
    ordered = await repository.find().sort(Token.amount).all()
    assert [token.amount for token in ordered] == [Decimal(-1), Decimal("9.5"), Decimal(10)]  # not "10" < "9.5"


class Attachment(bsonic.Model, collection="attachments"):
    name: Attr[str]
    data: Attr[bsonic.Binary]
    digest: Attr[bsonic.Binary | None] = field(default=None, subtype=5, min_length=16, max_length=16)


async def test_binary_fields_keep_their_subtypes_on_the_server(models: bsonic.Client) -> None:
    repository = models.model(Attachment)
    first = await repository.create(
        Attachment(name="a", data=bsonic.Binary(b"abc", 0x80), digest=bsonic.Binary(b"\x01" * 16, 5))
    )
    await repository.create(Attachment(name="b", data=bsonic.Binary(b"abc", 0)))
    await repository.create(Attachment(name="c", data=bsonic.Binary(b"\x00" * 16, 4)))
    stored = await repository.get_or_raise(first.id)
    assert stored.data == bsonic.Binary(b"abc", 0x80)
    assert stored.digest == bsonic.Binary(b"\x01" * 16, 5)
    # The subtype is part of the value: the same bytes of another subtype are another value.
    found = await repository.find(Attachment.data == bsonic.Binary(b"abc", 0x80)).all()
    assert [attachment.name for attachment in found] == ["a"]
    found = await repository.find(Attachment.data == bsonic.Binary(b"abc", 0)).all()
    assert [attachment.name for attachment in found] == ["b"]
    # save() sends the change of a subtype, which keeps the data.
    stored.data = bsonic.Binary(b"abc", 0x81)
    await stored.save()
    assert (await repository.get_or_raise(first.id)).data == bsonic.Binary(b"abc", 0x81)
    raw = await models.collection("attachments").find_one({"name": "c"})
    assert raw is not None
    assert raw["data"] == bsonic.Binary(b"\x00" * 16, 4) or raw["data"] == uuid.UUID(
        int=0
    )  # as documents without a model read it


class Nested(bsonic.Model, collection="nested_hosts"):
    name: Attr[str] = field(default="")
    extra: Attr[dict[str, object]] = field(default_factory=dict)
    other: Attr[dict[str, object]] = field(default_factory=dict)


async def test_odd_keys_in_any_values_nested_and_in_lists_are_kept_and_new_ones_refused_by_place(
    models: bsonic.Client,
) -> None:
    repository = models.model(Nested)
    document = {"name": "a", "extra": {"example.com": {"$meta": [{"a.b": 1}]}}, "other": {}}
    inserted = await repository.collection.insert_one(document)
    host = await repository.get_or_raise(inserted.inserted_id)
    host.name = "b"
    await host.save()  # the stored odd keys, nested and in a list of documents, are written back as they are
    host.other["example.com"] = 1  # the name is stored, but under extra: another place
    with pytest.raises(bsonic.InvalidDocumentError, match="keys must not contain"):
        await host.save()
    del host.other["example.com"]
    host.extra["new.key"] = 1
    with pytest.raises(bsonic.InvalidDocumentError, match="keys must not contain"):
        await host.save()
    del host.extra["new.key"]
    host.extra["example.com"] = {"$meta": [{"a.b": 2}]}  # replaced at the same places: save() cannot name the path
    with pytest.raises(ValueError, match="use put"):
        await host.save()
    await repository.put(host)
    stored = await repository.collection.find_one({"_id": inserted.inserted_id})
    assert stored is not None
    assert stored["extra"] == {"example.com": {"$meta": [{"a.b": 2}]}}


class Pinned(bsonic.Model, collection="pinned_hosts"):
    code: Attr[str] = field(immutable=True)
    labels: Attr[dict[str, str]] = field(default_factory=dict)


async def test_an_immutable_field_is_checked_on_a_document_with_odd_keys(models: bsonic.Client) -> None:
    repository = models.model(Pinned)
    inserted = await repository.collection.insert_one({"code": "x", "labels": {"example.com": "a"}})
    pinned = await repository.get_or_raise(inserted.inserted_id)
    pinned.labels["new"] = "b"
    await repository.put(pinned)  # puts the document with its stored key, and the immutable code unchanged
    assert (await repository.get_or_raise(inserted.inserted_id)).labels == {"example.com": "a", "new": "b"}
    pinned.code = "y"
    with pytest.raises(ValueError, match="immutable"):
        await repository.put(pinned)


async def test_a_projection_that_leaves_out_an_automatic_field_says_it_was_not_read(models: bsonic.Client) -> None:
    repository = models.model(Stamped)
    made = await repository.create(Stamped(n=1))
    partial = await repository.find(Stamped.id == made.id).only(Stamped.n).one()
    with pytest.raises(bsonic.FieldNotLoadedError, match="a projection left it out"):
        partial.made  # noqa: B018


class Checked(bsonic.Model, collection="checked_hosts"):
    name: Attr[str] = field(default="")
    labels: Attr[dict[str, str]] = field(default_factory=dict)

    @bsonic.validator
    def not_empty(self) -> None:
        if not self.name and self.labels:
            raise ValueError("a host with labels has a name")


class Computed(bsonic.Model, collection="computed_hosts"):
    name: Attr[str] = field(default="")
    labels: Attr[dict[str, str]] = field(default_factory=dict)

    @bsonic.stored
    def shout(self) -> str:
        return self.name.upper()


@pytest.mark.parametrize("model", [Checked, Computed])
async def test_update_of_an_instance_with_rules_or_stored_properties_writes_a_document_with_odd_keys(
    models: bsonic.Client, model: type[Checked | Computed]
) -> None:
    repository = models.model(model)
    inserted = await repository.collection.insert_one({"name": "a", "labels": {"example.com": "x"}})
    host = await repository.get_or_raise(inserted.inserted_id)
    updated = await host.update(model.name.set("b"))
    assert updated.name == "b"
    stored = await repository.collection.find_one({"_id": inserted.inserted_id})
    assert stored is not None
    assert stored["name"] == "b"
    assert stored["labels"] == {"example.com": "x"}


class Reading(bsonic.Document):
    at: Attr[datetime]
    samples: Attr[list[float]] = field(default_factory=list)


class Series(bsonic.Model, collection="series"):
    times: Attr[list[datetime]] = field(default_factory=list)
    by_name: Attr[dict[str, datetime]] = field(default_factory=dict)
    spans: Attr[list[timedelta]] = field(default_factory=list)
    floats: Attr[list[float]] = field(default_factory=list)
    amounts: Attr[list[Decimal]] = field(default_factory=list)
    grid: Attr[list[list[datetime]]] = field(default_factory=list)
    readings: Attr[list[Reading]] = field(default_factory=list)
    latest: Attr[Reading | None] = field(default=None)
    seen: Attr[set[datetime]] = field(default_factory=set)
    note: Attr[str] = field(default="")


def edit_in_place(series: Series, moment: datetime) -> None:
    series.times.append(moment)
    series.by_name["k"] = moment
    series.spans.append(timedelta(microseconds=1500))
    series.floats.append(3)  # type: ignore[arg-type]  # an int in a list[float]: stored as 3.0
    series.amounts.append(Decimal("1.50"))
    series.grid.append([moment])
    series.readings.append(Reading(at=datetime(2020, 1, 1, tzinfo=UTC)))
    series.readings[0].samples.append(5)  # type: ignore[arg-type]
    series.latest = Reading(at=datetime(2020, 1, 1, tzinfo=UTC))
    assert series.latest is not None
    series.latest.samples.append(7)  # type: ignore[arg-type]
    series.seen.add(moment)


def assert_stored_form(series: Series, moment: datetime) -> None:
    stored = moment.replace(microsecond=123000)
    assert series.times == [stored]
    assert series.times[0].microsecond == 123000
    assert series.by_name["k"].microsecond == 123000
    assert series.spans[0].microseconds % 1000 == 0
    assert [type(value) for value in series.floats] == [float]
    assert series.amounts == [Decimal("1.50")]
    assert series.grid[0][0].microsecond == 123000
    assert [type(value) for value in series.readings[0].samples] == [float]
    assert series.latest is not None
    assert [type(value) for value in series.latest.samples] == [float]
    assert {value.microsecond for value in series.seen} == {123000}


@pytest.mark.parametrize("how", ["save", "put", "create"])
async def test_a_write_leaves_the_containers_of_an_instance_as_stored(models: bsonic.Client, how: str) -> None:
    repository = models.model(Series)
    moment = datetime(2024, 5, 6, 7, 8, 9, 123456, tzinfo=UTC)
    if how == "save":
        series = await repository.create(Series())
        edit_in_place(series, moment)
        await repository.save(series)
    else:
        series = Series()
        edit_in_place(series, moment)
        await (repository.put if how == "put" else repository.create)(series)
    assert_stored_form(series, moment)
    read = await repository.get_or_raise(series.id)
    assert_stored_form(read, moment)
    assert read == series


async def test_a_save_that_changes_nothing_else_still_normalizes_a_container_edited_in_place(
    models: bsonic.Client,
) -> None:
    repository = models.model(Series)
    series = await repository.create(Series(times=[datetime(2024, 1, 1, tzinfo=UTC)]))
    moment = datetime(2024, 5, 6, 7, 8, 9, 123456, tzinfo=UTC)
    series.times.append(moment)
    await repository.save(series)
    assert series.times[1].microsecond == 123000
    assert series == await repository.get_or_raise(series.id)
    # Other fields are untouched objects.
    other = series.times
    series.note = "x"
    await repository.save(series)
    assert series.times is other


class Loose(bsonic.Model, collection="loose"):
    anything: Attr[Any] = field(default=None)
    either: Attr[list[datetime] | str] = field(default_factory=list)


class Branch(bsonic.Document):
    stamps: Attr[list[datetime]] = field(default_factory=list)
    children: Attr[list[Branch]] = field(default_factory=list)


class Tree(bsonic.Model, collection="trees"):
    root: Attr[Branch | None] = field(default=None)


async def test_any_values_and_documents_that_hold_themselves_are_left_as_stored(models: bsonic.Client) -> None:
    moment = datetime(2024, 5, 6, 7, 8, 9, 123456, tzinfo=UTC)
    loose = await models.model(Loose).create(Loose(anything={"at": [moment]}, either=[moment]))
    assert loose.anything["at"][0].microsecond == 123000
    assert loose.either[0].microsecond == 123000  # type: ignore[index]
    assert loose == await models.model(Loose).get_or_raise(loose.id)

    tree = await models.model(Tree).create(Tree(root=Branch(children=[Branch(children=[Branch()])])))
    assert tree.root is not None
    tree.root.children[0].children.append(Branch())  # a document of a document, edited in place
    tree.root.children[0].children[0].children.append(Branch())
    leaf = tree.root.children[0].children[0].children[0]
    leaf.stamps.append(moment)
    await models.model(Tree).save(tree)
    assert leaf.stamps[0].microsecond == 123000
    assert tree == await models.model(Tree).get_or_raise(tree.id)


def test_only_models_that_can_hold_what_a_write_fixes_look_for_it() -> None:
    assert bsonic._schema.schema_of(Series).forms
    assert bsonic._schema.schema_of(Loose).forms
    assert [name for name, _ in bsonic._schema.schema_of(Tree).forms] == ["root"]
    assert bsonic._schema.schema_of(Account).forms  # shapes: documents that hold floats
    assert not bsonic._schema.schema_of(Address).forms


async def test_a_batch_write_leaves_the_containers_as_stored(models: bsonic.Client) -> None:
    repository = models.model(Series)
    moment = datetime(2024, 5, 6, 7, 8, 9, 123456, tzinfo=UTC)
    series = Series()
    edit_in_place(series, moment)
    await repository.batch_create([series])
    assert_stored_form(series, moment)


class Point(NamedTuple):
    at: datetime
    label: str = ""


async def test_a_named_tuple_in_an_any_value_is_left_as_it_is(models: bsonic.Client) -> None:
    moment = datetime(2024, 5, 6, 7, 8, 9, 123456, tzinfo=UTC)
    loose = Loose(anything=(moment, "x"), either=[moment])
    await models.model(Loose).create(loose)
    assert loose.either[0].microsecond == 123000  # type: ignore[index]
    assert loose.anything == (moment.replace(microsecond=123000), "x")
    point = Loose(anything=Point(moment, "y"))
    await models.model(Loose).create(point)  # (stored as an array; the instance keeps its own class)
    assert isinstance(point.anything, Point)


class Plan(bsonic.Model, collection="plans"):
    starts_at: Attr[datetime]
    months: Attr[int] = field(default=1)
    ends_at: Attr[datetime] = field(
        default_factory=lambda values: values["starts_at"] + timedelta(days=30 * values["months"])
    )


async def test_a_default_that_takes_the_earlier_values_is_read_from_documents_that_lack_the_field(
    models: bsonic.Client,
) -> None:
    repository = models.model(Plan)
    made = await repository.create(Plan(starts_at=datetime(2026, 1, 1, tzinfo=UTC), months=2))
    assert made.ends_at == datetime(2026, 3, 2, tzinfo=UTC)
    # Another writer's document without the field: the factory runs on read, with the stored values.
    collection = models.collection("plans")
    await collection.update_one({"_id": made.id}, {"$unset": {"ends_at": ""}})
    read = await repository.get_or_raise(made.id)
    assert read.ends_at == made.ends_at
    await collection.update_one({"_id": made.id}, {"$set": {"months": 3}})
    assert (await repository.get_or_raise(made.id)).ends_at == datetime(2026, 4, 1, tzinfo=UTC)


async def test_a_partial_read_of_a_field_the_document_lacks_gives_its_default(models: bsonic.Client) -> None:
    repository = models.model(Plan)
    made = await repository.create(Plan(starts_at=datetime(2026, 1, 1, tzinfo=UTC), months=2))
    await models.collection("plans").update_one({"_id": made.id}, {"$unset": {"months": "", "ends_at": ""}})
    (read,) = await repository.find().only(Plan.months).all()
    assert read.months == 1
    with pytest.raises(bsonic.FieldNotLoadedError):
        _ = read.ends_at
    # A default that reads earlier fields gets those the read has; one it lacks leaves the field unread.
    (read,) = await repository.find().only(Plan.starts_at, Plan.months, Plan.ends_at).all()
    assert read.ends_at == datetime(2026, 1, 31, tzinfo=UTC)
    (read,) = await repository.find().only(Plan.months, Plan.ends_at).all()
    assert read.months == 1
    with pytest.raises(bsonic.FieldNotLoadedError):
        _ = read.ends_at
    # The defaults count as read: writes of the partial instance leave them out, as after a whole read.
    collection = models.collection("plans")
    await repository.save(read)
    stored = await collection.find_one({"_id": made.id})
    assert stored is not None
    assert "months" not in stored
    await repository.update(read, Plan.starts_at.set(datetime(2026, 2, 1, tzinfo=UTC)))
    assert read.months == 1
    (read,) = await repository.find().only(Plan.months).all()
    read.months = 4
    await repository.save(read)
    stored = await collection.find_one({"_id": made.id})
    assert stored is not None
    assert stored["months"] == 4


async def test_an_upsert_whose_default_reads_a_field_it_does_not_know_says_so(models: bsonic.Client) -> None:
    repository = models.model(Plan)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    with pytest.raises(ValueError, match=r"upsert of Plan: the default of ends_at reads 'starts_at'.*set_on_insert"):
        await repository.update(bsonic.ObjectId(), Plan.starts_at.set(start), upsert=True)
    new_id = bsonic.ObjectId()  # naming the field the default derives from lets the upsert insert
    await repository.update(new_id, Plan.starts_at.set(start), Plan.ends_at.set_on_insert(start), upsert=True)
    assert (await repository.get_or_raise(new_id)).ends_at == start


async def test_an_upsert_whose_default_reads_what_the_filter_fixes_says_what_it_does_not_give(
    models: bsonic.Client,
) -> None:
    repository = models.model(Plan)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    with pytest.raises(ValueError, match=r"the default of ends_at reads 'starts_at', which an upsert does not give it"):
        await repository.update_many(Plan.starts_at == start, Plan.months.set(2), upsert=True)


class Keyed(bsonic.Model, collection="keyed"):
    id: Attr[str] = bsonic.id_field(default_factory=lambda values: values["code"])
    note: Attr[str] = field(default="x")


async def test_an_upsert_by_filter_whose_id_default_reads_a_value_says_what_it_does_not_give(
    models: bsonic.Client,
) -> None:
    with pytest.raises(ValueError, match=r"the default of id reads 'code', which an upsert does not give it"):
        await models.model(Keyed).update_many(Keyed.note == "x", Keyed.note.set("y"), upsert=True)
