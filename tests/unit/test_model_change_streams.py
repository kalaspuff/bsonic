"""Model change streams without a server: decoding, entities, fragments, tokens and refusals.

The native stream is replaced by one that returns scripted batches of BSON change events.
"""

from __future__ import annotations

import pickle
from datetime import UTC, datetime
from typing import Any, Literal

import pytest
from pydantic import BaseModel, Field

import bsonic
from bsonic import Attr, RawBatch, Timestamp, _core, field

URI = "mongodb://127.0.0.1:1/app"  # nothing listens on port 1: nothing in these tests connects
WALL = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)


class Address(bsonic.Document):
    city: Attr[str]


class Order(bsonic.Model, collection="orders", change_stream_images=True):
    status: Attr[str] = field(default="new")
    total: Attr[int] = field(default=0)
    placed: Attr[datetime | None] = field(default=None)
    address: Attr[Address | None] = field(default=None)
    tags: Attr[list[str]] = field(default_factory=list)
    labels: Attr[dict[str, int]] = field(default_factory=dict)


class Note(bsonic.Model, collection="notes"):
    text: Attr[str] = field(default="")


class Vehicle(bsonic.Model, collection="vehicles", type_attribute="kind", change_stream_images=True):
    wheels: Attr[int] = field(default=4)


class Car(Vehicle, entity="car"):
    doors: Attr[int] = field(default=4)


class Truck(Vehicle, entity="truck"):
    load: Attr[int] = field(default=0)


class Street(BaseModel):
    name: str


class Payment(bsonic.PydanticModel, collection="payments"):
    amount: int = 0
    street: Street | None = None
    notes: list[str] = Field(default_factory=list)


class Scripted:
    """Stands in for the native change stream: returns the scripted batches, then ends."""

    def __init__(self, *batches: tuple[list[dict[str, Any]], dict[str, Any] | None]) -> None:
        self.batches = list(batches)
        self.exhausted = False
        self.closed = False

    async def next_batch(self, *, stats: object = None) -> tuple[RawBatch, dict[str, Any] | None]:
        if not self.batches:
            self.exhausted = True
            return RawBatch.from_documents([]), None
        events, token = self.batches.pop(0)
        self.exhausted = not self.batches
        return RawBatch.from_documents([_core.encode(event) for event in events]), token

    def close(self) -> None:
        self.closed = True
        self.exhausted = True


def scripted[S: bsonic.ModelChangeStream[Any]](
    stream: S, *batches: tuple[list[dict[str, Any]], dict[str, Any] | None]
) -> tuple[S, Scripted]:
    native = Scripted(*batches)

    async def open_stream() -> Any:
        return native

    stream._open = open_stream
    return stream, native


def oid(number: int) -> bsonic.ObjectId:
    return bsonic.ObjectId(f"{number:024x}")


def event(number: int, operation: str, coll: str = "orders", **parts: Any) -> dict[str, Any]:
    found: dict[str, Any] = {
        "_id": {"_data": f"event-{number}"},
        "operationType": operation,
        "clusterTime": Timestamp(1_800_000_000, number),
        "wallTime": WALL,
        "ns": {"db": "app", "coll": coll},
    }
    if operation != "invalidate":
        found["documentKey"] = {"_id": parts.pop("id", oid(number))}
    found.update(parts)
    return found


@pytest.fixture
async def client() -> Any:
    async with bsonic.Client(URI) as client:
        yield client


async def test_an_insert_is_a_typed_change_with_the_model_instance(client: bsonic.Client) -> None:
    order_id = bsonic.ObjectId()
    document = {"_id": order_id, "status": "paid", "total": 7, "address": {"city": "Lund"}}
    stream, _ = scripted(
        client.model(Order).watch(), ([event(1, "insert", id=order_id, fullDocument=document)], {"_data": "after"})
    )
    change = await anext(stream)
    assert change.operation_type == "insert"
    assert change.model is Order
    assert change.id == order_id
    assert change.key == {"_id": order_id}
    assert isinstance(change.new, Order)
    assert change.new.status == "paid"
    assert change.new.address == Address(city="Lund")
    assert change.old is None
    assert change.update is None
    assert change.resume_token == {"_data": "event-1"}
    assert isinstance(change.resume_token, bsonic.ResumeToken)
    assert change.cluster_time == Timestamp(1_800_000_000, 1)
    assert change.wall_time == WALL
    assert change.namespace == "app.orders"
    assert change.event["operationType"] == "insert"
    assert "fullDocument" not in change.event
    assert stream.resume_token == {"_data": "after"}  # the batch's token after its last change
    change.new.status = "shipped"  # bound to the repository: it can write itself
    assert change.new._bsonic_repo is client.model(Order)  # pyright: ignore[reportAttributeAccessIssue]


async def test_an_update_description_is_typed_by_the_fields_paths(client: bsonic.Client) -> None:
    placed = datetime(2026, 1, 2, tzinfo=UTC)
    description = {
        "updatedFields": {
            "placed": placed,
            "address": {"city": "Lund"},
            "tags.1": "gift",
            "labels.de": 3,
            "undeclared": {"a": 1},
            "total": 9,
        },
        "removedFields": ["note"],
        "truncatedArrays": [{"field": "tags", "newSize": 2}],
    }
    stream, _ = scripted(client.model(Order).watch(), ([event(1, "update", updateDescription=description)], None))
    change = await anext(stream)
    update = change.update
    assert update is not None
    assert update.updated["placed"] == placed
    assert update.updated["address"] == Address(city="Lund")
    assert update.updated["tags.1"] == "gift"
    assert update.updated["labels.de"] == 3
    assert update.updated["undeclared"] == {"a": 1}
    assert update.removed == ("note",)
    assert update.truncated == {"tags": 2}
    assert update.get(Order.total) == 9
    assert update.get(Order.status, "same") == "same"
    assert update.get("undeclared") == {"a": 1}
    assert update.touches(Order.total)
    assert update.touches(Order.address.city)  # its document was set whole
    assert update.touches(Order.tags)  # an element set, and the array truncated
    assert update.touches("note")
    assert not update.touches(Order.status)
    assert change.new is None  # no full_document=
    with pytest.raises(TypeError, match="expected a path"):
        update.touches(3)  # type: ignore[arg-type]


class Login(bsonic.Document):
    name: Attr[str] = field(default="")
    password: Attr[str] = field(default="", secret=True)


class Card(bsonic.Document):
    kind: Attr[Literal["card"]] = field(default="card")


class Voucher(bsonic.Document):
    kind: Attr[Literal["voucher"]] = field(default="voucher")
    code: Attr[str] = field(default="", secret=True)


class Account(bsonic.Model, collection="accounts"):
    token: Attr[str] = field(default="", secret=True)
    login: Attr[Login | None] = field(default=None)
    payment: Attr[Card | Voucher | None] = field(default=None, discriminator="kind")
    name: Attr[str] = field(default="")


async def test_an_update_description_hides_the_values_of_secret_fields(client: bsonic.Client) -> None:
    description = {
        "updatedFields": {
            "token": "S3NTINEL",
            "login.password": "S3NTINEL",
            "login": {"name": "ada", "password": "S3NTINEL"},
            "payment": {"kind": "voucher", "code": "S3NTINEL"},
            "payment.code": "S3NTINEL",
            "name": "Ada",
        },
    }
    stream, _ = scripted(
        client.model(Account).watch(), ([event(1, "update", coll="accounts", updateDescription=description)], None)
    )
    change = await anext(stream)
    update = change.update
    assert update is not None
    assert update.updated["token"] == "S3NTINEL"  # the values themselves are there
    for shown in (repr(update), repr(change)):
        assert "S3NTINEL" not in shown, shown
    assert repr(update) == (
        "UpdateDescription(updated={'token': <secret>, 'login.password': <secret>, 'login': <secret>, "
        "'payment': <secret>, 'payment.code': <secret>, 'name': 'Ada'}, removed=(), truncated={})"
    )


async def test_a_change_that_does_not_fit_raises_and_the_stream_goes_on(client: bsonic.Client) -> None:
    bad_update = event(1, "update", updateDescription={"updatedFields": {"total": "seven"}, "removedFields": []})
    bad_image = event(2, "insert", fullDocument={"_id": oid(2), "total": 2.5})
    good = event(3, "delete")
    stream, _ = scripted(client.model(Order).watch(), ([bad_update, bad_image, good], {"_data": "after"}))
    with pytest.raises(bsonic.ChangeDecodeError) as caught:
        await anext(stream)
    assert caught.value.resume_token == {"_data": "event-1"}
    assert stream.resume_token == {"_data": "event-1"}  # past it: resuming there goes on after it
    assert caught.value.model is Order
    assert caught.value.id == oid(1)
    assert [error.path for error in caught.value.errors] == ["total"]
    assert "seven" not in str(caught.value)
    with pytest.raises(bsonic.ChangeDecodeError) as caught:
        await anext(stream)
    assert caught.value.resume_token == {"_data": "event-2"}
    assert [error.path for error in caught.value.errors] == ["total"]
    assert isinstance(caught.value, bsonic.DocumentDecodeError)
    change = await anext(stream)
    assert (change.operation_type, change.id) == ("delete", oid(3))
    assert stream.resume_token == {"_data": "after"}


async def test_a_change_that_does_not_fit_masks_the_keys_of_dicts_in_its_message(client: bsonic.Client) -> None:
    # A key of a dict field may be data (an email address): the message shows [...], as reads do.
    key = "-".join(("ada", "example", "com"))
    updated = {
        f"labels.{key}": "seven",
        "labels": {key: "eight"},
        "address.city": 5,
        "tags.1": 6,
        f"labels.user[{key}]": "nine",  # brackets in a stored key are part of the key
    }
    bad = event(1, "update", updateDescription={"updatedFields": updated, "removedFields": []})
    stream, _ = scripted(client.model(Order).watch(), ([bad], None))
    with pytest.raises(bsonic.ChangeDecodeError) as caught:
        await anext(stream)
    assert key not in str(caught.value)
    assert str(caught.value) == (
        "a change of Order does not fit the model: labels[…]: expected int, got BSON string; "
        "labels[…]: expected int, got BSON string; address.city: expected str, got BSON int; "
        "tags.1: expected str, got BSON int; labels[…][…]: expected int, got BSON string"
    )
    assert caught.value.errors[0].path == f"labels.{key}"  # the attributes keep it


async def test_the_fragments_of_a_split_event_are_joined(client: bsonic.Client) -> None:
    first = event(1, "insert", splitEvent={"fragment": 1, "of": 3})
    second = {
        "_id": {"_data": "event-1b"},
        "splitEvent": {"fragment": 2, "of": 3},
        "fullDocument": {"_id": oid(1), "total": 5},
    }
    third = {"_id": {"_data": "event-1c"}, "splitEvent": {"fragment": 3, "of": 3}, "fullDocumentBeforeChange": None}
    stream, _ = scripted(
        client.model(Order).watch(),
        ([], {"_data": "start"}),
        ([first, second], {"_data": "mid-split"}),
        ([third, event(2, "delete")], {"_data": "after"}),
    )
    await stream.start()
    assert stream.resume_token == {"_data": "start"}
    assert await stream.try_next() is None  # the event is not whole yet
    assert stream.resume_token == {"_data": "start"}  # never in the middle of a split event
    change = await stream.try_next()
    assert change is not None
    assert change.operation_type == "insert"
    assert change.new is not None
    assert change.new.total == 5
    assert change.resume_token == {"_data": "event-1c"}
    assert "splitEvent" not in change.event
    assert stream.resume_token == {"_data": "event-1c"}
    assert (await anext(stream)).operation_type == "delete"


async def test_an_invalidation_ends_the_stream(client: bsonic.Client) -> None:
    stream, native = scripted(
        client.model(Order).watch(),
        ([event(1, "delete"), event(2, "invalidate")], {"_data": "after"}),
        ([event(3, "insert", fullDocument={"_id": oid(3)})], None),
    )
    assert (await anext(stream)).id == oid(1)
    with pytest.raises(bsonic.ChangeStreamInvalidatedError, match=r"start_after=error\.resume_token") as caught:
        await anext(stream)
    assert caught.value.resume_token == {"_data": "event-2"}
    assert stream.resume_token == {"_data": "event-2"}
    assert native.closed
    assert not stream.alive
    with pytest.raises(StopAsyncIteration):
        await anext(stream)
    assert await stream.try_next() is None


async def test_a_subclass_watches_its_own_entities(client: bsonic.Client) -> None:
    car = {"_id": oid(1), "kind": "car", "doors": 2}
    truck = {"_id": oid(2), "kind": "truck", "load": 9}
    stream, _ = scripted(
        client.model(Car).watch(full_document="update_lookup", full_document_before_change="when_available"),
        (
            [
                event(1, "insert", id=oid(2), fullDocument=truck),
                event(2, "insert", id=oid(1), fullDocument=car),
                event(3, "delete", id=oid(2), fullDocumentBeforeChange=truck),
                event(4, "delete", id=oid(1), fullDocumentBeforeChange=car),
                event(5, "update", id=oid(1), updateDescription={"updatedFields": {"doors": 4}}, fullDocument=None),
                event(6, "update", id=oid(2), updateDescription={"updatedFields": {"load": 1}}, fullDocument=truck),
            ],
            {"_data": "after"},
        ),
    )
    inserted = await anext(stream)
    assert (inserted.operation_type, type(inserted.new), inserted.model) == ("insert", Car, Car)
    deleted = await anext(stream)
    assert deleted.operation_type == "delete"
    assert isinstance(deleted.old, Car)
    assert deleted.new is None
    with pytest.raises(bsonic.ChangeDecodeError, match="carries no document to tell its entity by") as caught:
        await anext(stream)
    assert caught.value.resume_token == {"_data": "event-5"}
    assert await stream.try_next() is None  # the truck's update is dropped
    assert stream.resume_token == {"_data": "after"}


async def test_a_base_model_reads_each_document_as_its_entity(client: bsonic.Client) -> None:
    stream, _ = scripted(
        client.model(Vehicle).watch(),
        (
            [
                event(1, "insert", fullDocument={"_id": oid(1), "kind": "car", "doors": 2}),
                event(2, "insert", fullDocument={"_id": oid(2), "kind": "truck", "load": 9}),
                event(3, "delete"),
            ],
            None,
        ),
    )
    classes = [type(change.new) async for change in stream]
    assert classes == [Car, Truck, type(None)]


async def test_several_models_go_by_namespace(client: bsonic.Client) -> None:
    stream, _ = scripted(
        client.watch(Order, Note, Payment),
        (
            [
                event(1, "insert", "notes", fullDocument={"_id": oid(1), "text": "hi"}),
                event(2, "insert", "orders", fullDocument={"_id": oid(2)}),
                event(3, "insert", "payments", fullDocument={"_id": oid(3), "amount": 4, "street": {"name": "Main"}}),
                event(4, "insert", "other", fullDocument={"_id": oid(4)}),
                event(5, "update", "payments", updateDescription={"updatedFields": {"street": {"name": "High"}}}),
            ],
            None,
        ),
    )
    seen = [change async for change in stream]
    assert [(change.model, type(change.new)) for change in seen] == [
        (Note, Note),
        (Order, Order),
        (Payment, Payment),
        (Payment, type(None)),
    ]
    assert seen[0].namespace == "app.notes"
    payment = seen[2].new
    assert isinstance(payment, Payment)
    assert payment.street == Street(name="Main")
    update = seen[3].update
    assert update is not None
    assert update.updated["street"] == Street(name="High")
    assert repr(stream).startswith("<bsonic.ModelChangeStream Order, Note, Payment ")


async def test_operations_not_watched_are_dropped(client: bsonic.Client) -> None:
    stream, _ = scripted(
        client.model(Order).watch(operations=("insert",)),
        ([event(1, "delete"), event(2, "insert", fullDocument={"_id": oid(2)})], None),
    )
    assert [change.id async for change in stream] == [oid(2)]


async def test_closing_drops_what_is_buffered(client: bsonic.Client) -> None:
    stream, native = scripted(
        client.model(Order).watch(), ([event(1, "delete"), event(2, "delete")], None), ([], {"_data": "later"})
    )
    async with stream:
        assert repr(stream) == "<bsonic.ModelChangeStream Order open, 2 buffered>"
        assert (await anext(stream)).id == oid(1)
    assert native.closed
    assert not stream.alive
    assert await stream.try_next() is None
    assert repr(stream) == "<bsonic.ModelChangeStream Order closed>"


def test_images_need_change_stream_images(client: bsonic.Client) -> None:
    with pytest.raises(bsonic.ConfigurationError, match=r"change_stream_images=True \(class Note"):
        client.model(Note).watch(full_document="when_available")
    with pytest.raises(bsonic.ConfigurationError, match="reads pre-images"):
        client.model(Note).watch(full_document_before_change="required")
    with pytest.raises(bsonic.ConfigurationError, match="change_stream_images"):
        client.watch(Order, Note, full_document_before_change="when_available")
    client.model(Note).watch(full_document="update_lookup")  # needs no images


def test_a_subclass_needs_what_tells_its_entities(client: bsonic.Client) -> None:
    with pytest.raises(bsonic.ConfigurationError, match="updates need full_document="):
        client.model(Car).watch()
    with pytest.raises(bsonic.ConfigurationError, match="deletes need full_document_before_change="):
        client.model(Car).watch(full_document="update_lookup")
    client.model(Car).watch(operations=("insert", "replace"))
    client.model(Car).watch(operations=("insert", "update"), full_document="update_lookup")
    client.model(Car).watch(full_document_before_change="when_available")
    client.model(Vehicle).watch()  # the base model reads every entity's changes


def test_arguments_are_checked_before_anything_is_sent(client: bsonic.Client) -> None:
    orders = client.model(Order)
    with pytest.raises(TypeError, match="operations must be a collection"):
        orders.watch(operations="insert")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="got 'drop'"):
        orders.watch(operations=("insert", "drop"))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="operations is empty"):
        orders.watch(operations=())
    with pytest.raises(ValueError, match="at most one of"):
        orders.watch(resume_after={"_data": "a"}, start_at=Timestamp(1, 1))
    with pytest.raises(TypeError, match="raw_pipeline holds stages"):
        orders.watch(raw_pipeline=["$match"])  # type: ignore[list-item]
    with pytest.raises(TypeError, match="Vehicle and its subclass Car"):
        client.watch(Vehicle, Car, full_document_before_change="when_available", full_document="update_lookup")
    with pytest.raises(TypeError, match="got Order twice"):
        client.watch(Order, Order)
    with pytest.raises(TypeError, match="unexpected keyword argument 'pipeline'"):
        client.watch(Order, pipeline=[])  # type: ignore[call-overload]
    with pytest.raises(TypeError, match="a repository is of a model class"):
        client.watch(Address)  # type: ignore[call-overload]
    assert isinstance(client.watch(), bsonic.ChangeStream)
    assert isinstance(client.watch(pipeline=[]), bsonic.ChangeStream)


def test_sibling_entities_share_a_stream(client: bsonic.Client) -> None:
    both = client.watch(Car, Truck, full_document="update_lookup", full_document_before_change="when_available")
    assert isinstance(both, bsonic.ModelChangeStream)


# ---- resume tokens -------------------------------------------------------------------------------


def test_a_resume_token_goes_to_text_and_back() -> None:
    token = bsonic.ResumeToken({"_data": "8263A1B2C3"})
    text = token.to_text()
    assert isinstance(text, str)
    assert "=" not in text
    again = bsonic.ResumeToken.from_text(text)
    assert again == token
    assert again == {"_data": "8263A1B2C3"}
    assert hash(again) == hash(token)
    assert dict(again) == {"_data": "8263A1B2C3"}
    assert again["_data"] == "8263A1B2C3"
    assert len(again) == 1
    assert repr(again) == "ResumeToken({'_data': '8263A1B2C3'})"
    assert pickle.loads(pickle.dumps(token)) == token
    assert token != {"_data": "other"}
    assert token != "8263A1B2C3"


def test_a_resume_token_refuses_what_is_not_one() -> None:
    with pytest.raises(TypeError, match="a resume token is a mapping"):
        bsonic.ResumeToken("8263")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match=r"not the text of a resume token"):
        bsonic.ResumeToken.from_text("not base64 of BSON!")
    with pytest.raises(ValueError, match=r"not the text of a resume token"):
        bsonic.ResumeToken.from_text("AAAA")
    with pytest.raises(TypeError, match="takes a str"):
        bsonic.ResumeToken.from_text(b"AAAA")  # type: ignore[arg-type]


# ---- the class keyword ---------------------------------------------------------------------------


def options(cls: type) -> Any:
    return type.__getattribute__(cls, "__bsonic_options__")


def test_change_stream_images_is_declared_where_the_collection_is() -> None:
    assert options(Car).change_stream_images  # inherited
    assert options(Payment).change_stream_images is False
    with pytest.raises(TypeError, match="change_stream_images= is for models"):

        class Embedded(bsonic.Document, change_stream_images=True):  # type: ignore[call-arg]
            pass

    with pytest.raises(TypeError, match="change_stream_images must be a bool"):

        class Wrong(bsonic.Model, collection="wrong", change_stream_images="yes"):  # type: ignore[arg-type]
            pass

    with pytest.raises(TypeError, match="declared where the collection is"):

        class Bike(Vehicle, entity="bike", change_stream_images=True):
            pass

    with pytest.raises(TypeError, match="declared where the collection is"):

        class Receipt(Payment, entity="receipt", change_stream_images=False):
            pass

    class Kept(bsonic.PydanticModel, collection="kept", change_stream_images=True):
        amount: int = 0

    assert options(Kept).change_stream_images

    class Base(bsonic.Model, abstract=True, change_stream_images=True):
        pass

    class Ledger(Base, collection="ledgers"):
        pass

    assert options(Ledger).change_stream_images


class Grid(bsonic.Document):
    size: Attr[int] = field(default=1)


class Stack(bsonic.Document):
    size: Attr[int] = field(default=1)


class Layout(bsonic.Model, collection="layouts"):
    layout: Attr[Literal["grid", "stack"]]
    content: Attr[Grid | Stack] = field(chosen_by=("layout", {"grid": Grid, "stack": Stack}))


async def test_a_union_chosen_by_a_field_is_as_stored_in_an_update_description(client: bsonic.Client) -> None:
    # An updated field comes without the document that holds it, whose layout chooses the member.
    description = {"updatedFields": {"content": {"size": 2}, "layout": "stack"}}
    stream, _ = scripted(
        client.model(Layout).watch(), ([event(1, "update", coll="layouts", updateDescription=description)], None)
    )
    change = await anext(stream)
    assert change.update is not None
    assert change.update.updated == {"content": {"size": 2}, "layout": "stack"}
    document = {"_id": bsonic.ObjectId(), "layout": "stack", "content": {"size": 2}}
    stream, _ = scripted(
        client.model(Layout).watch(), ([event(2, "insert", coll="layouts", fullDocument=document)], None)
    )
    change = await anext(stream)
    assert isinstance(change.new, Layout)
    assert type(change.new.content) is Stack
