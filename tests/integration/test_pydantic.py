"""Pydantic models on a real server: writes, exact and validated reads, queries, indexes and batches."""

from __future__ import annotations

import warnings
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind
from pydantic import (
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    HttpUrl,
    Tag,
    ValidationInfo,
    field_validator,
    model_validator,
)

import bsonic
from bsonic import ObjectId


class Address(BaseModel):
    street: str
    city: str


class Customer(bsonic.PydanticModel, collection="customers"):
    email: Annotated[str, bsonic.Unique()]
    name: str = Field(min_length=1)
    nickname: Annotated[str | None, bsonic.StoredName("nick")] = None
    visits: int = Field(default=0, ge=0, le=10)
    tags: list[str] = Field(default_factory=list)
    address: Address | None = None
    website: HttpUrl | None = None
    created_at: Annotated[datetime | None, bsonic.CreatedAt()] = None
    updated_at: Annotated[datetime | None, bsonic.UpdatedAt()] = None
    version: Annotated[str | None, bsonic.Version()] = None

    by_city = bsonic.Index("address.city")


class Team(bsonic.PydanticModel, collection="teams"):
    """Validated on reads (a field validator), and its model validator runs before writes."""

    name: str
    members: list[str] = Field(default_factory=list)
    version: Annotated[str | None, bsonic.Version()] = None

    @field_validator("name")
    @classmethod
    def lower(cls, value: str) -> str:
        return value.lower()

    @model_validator(mode="after")
    def small(self) -> Team:
        if len(self.members) > 3:
            raise ValueError("a team has at most 3 members")
        return self


class Profile(bsonic.PydanticModel, collection="profiles", on_decode_error="skip"):
    model_config = ConfigDict(extra="allow")

    display_name: str = Field(alias="displayName")


class Payment(bsonic.PydanticModel, collection="payments"):
    amount: int


class CardPayment(Payment, entity="card"):
    last4: str


class InvoicePayment(Payment, entity="invoice"):
    number: int


class Card(BaseModel):
    kind: Literal["card"] = "card"
    last4: str


class Invoice(BaseModel):
    kind: Literal["invoice"] = "invoice"
    number: int


class Order(bsonic.PydanticModel, collection="orders"):
    payment: Card | Invoice = Field(discriminator="kind")


class Checkout(bsonic.PydanticModel, collection="orders"):
    """Order without discriminator=: the members' kind tells them apart (inferred)."""

    payment: Card | Invoice


async def stored(client: bsonic.Client, model: type[bsonic.PydanticModel], id: Any) -> dict[str, Any]:
    document = await client.model(model).collection.find_one({"_id": id})
    assert document is not None
    return document


# ---- writes ---------------------------------------------------------------------------------------


async def test_create_sets_the_automatic_fields_and_reads_back_equal(models: bsonic.Client) -> None:
    ada = await Customer.create(models, email="ada@example.com", name="Ada", website="https://example.com")  # pyright: ignore[reportArgumentType]
    assert ada.is_loaded
    assert ada.created_at is not None
    assert ada.created_at == ada.updated_at
    assert ada.created_at.microsecond % 1000 == 0  # as stored: to the millisecond
    assert {"created_at", "updated_at", "version"} <= ada.model_fields_set
    document = await stored(models, Customer, ada.id)
    assert document == {
        "_id": ada.id,
        "email": "ada@example.com",
        "name": "Ada",
        "nick": None,
        "visits": 0,
        "tags": [],
        "address": None,
        "website": "https://example.com/",
        "created_at": ada.created_at,
        "updated_at": ada.updated_at,
        "version": ada.version,
    }
    loaded = await Customer.get(models, ada.id)
    assert loaded == ada
    assert loaded is not None
    assert loaded.is_loaded
    assert await Customer.get(models, ObjectId()) is None


async def test_save_writes_only_what_changed_and_checks_the_version(models: bsonic.Client) -> None:
    customers = models.model(Customer)
    address = Address(street="S", city="Oslo")
    ada = await customers.create(Customer(email="ada@example.com", name="Ada", address=address))
    await customers.collection.update_one({"_id": ada.id}, {"$set": {"legacy": "kept", "address.zip": "0150"}})
    loaded = await customers.get_or_raise(ada.id)
    loaded.nickname = "A"
    loaded.address.city = "Bergen"  # pyright: ignore[reportOptionalMemberAccess]  # a change in place
    await loaded.save()
    document = await stored(models, Customer, ada.id)
    assert document["nick"] == "A"
    assert document["address"] == {"street": "S", "city": "Bergen", "zip": "0150"}
    assert document["legacy"] == "kept"
    assert document["version"] == loaded.version != ada.version
    ada.name = "Mine"
    with pytest.raises(bsonic.VersionConflictError) as caught:
        await ada.save()
    assert isinstance(caught.value.document, Customer)
    await ada.refresh()
    assert (ada.nickname, ada.version) == ("A", loaded.version)
    await customers.put(ada)
    assert (await stored(models, Customer, ada.id))["legacy"] == "kept"


async def test_update_actions_check_values_and_guard_bounds(models: bsonic.Client) -> None:
    ada = await Customer.create(models, email="ada@example.com", name="Ada", visits=9)
    await ada.update(bsonic.attr(Customer.tags).append(["vip"]), bsonic.attr(Customer.name).set("Countess"))
    assert (ada.tags, ada.name) == (["vip"], "Countess")
    await ada.increment(bsonic.attr(Customer.visits))
    assert ada.visits == 10
    with pytest.raises(bsonic.ValidationError, match="le=10"):
        await ada.increment(bsonic.attr(Customer.visits))  # 10 is the bound
    with pytest.raises(bsonic.ValidationError, match="String should have at least 1 character"):
        await ada.update(bsonic.attr(Customer.name).set(""))
    # A str, as pydantic takes one for an HttpUrl (type checkers want the HttpUrl).
    await ada.update(bsonic.attr(Customer.website).set("https://bsonic.dev"))  # pyrefly: ignore[no-matching-overload]
    assert ada.website == HttpUrl("https://bsonic.dev/")
    assert (await stored(models, Customer, ada.id))["website"] == "https://bsonic.dev/"


async def test_unique_fields_raise_unique_constraint_errors(models: bsonic.Client) -> None:
    await models.ensure_indexes(Customer)
    await Customer.create(models, email="ada@example.com", name="Ada")
    with pytest.raises(bsonic.UniqueConstraintError, match=r"Customer\.email is taken") as raised:
        await Customer.create(models, email="ada@example.com", name="Other")
    assert raised.value.fields == ("email",)
    customers = models.model(Customer)
    found, created = await customers.get_or_create(Customer.email == "ada@example.com", name="Ignored")  # pyright: ignore[reportArgumentType]
    assert (found.name, created) == ("Ada", False)
    new, created = await customers.get_or_create(Customer.email == "new@example.com", name="New")  # pyright: ignore[reportArgumentType]
    assert created
    assert isinstance(new, Customer)
    assert (await stored(models, Customer, new.id))["name"] == "New"


async def test_model_validators_run_before_writes(models: bsonic.Client) -> None:
    team = await Team.create(models, name="Core", members=["a"])
    assert team.name == "core"
    team.members.extend(["b", "c", "d"])  # in place: pydantic does not see it
    with pytest.raises(bsonic.ValidationError, match="a team has at most 3 members"):
        await team.save()
    team.members.pop()
    await team.save()
    assert (await stored(models, Team, team.id))["members"] == ["a", "b", "c"]


class Bill(bsonic.PydanticModel, collection="bills"):
    status: Literal["draft", "paid"] = "draft"
    paid_with: str | None = None
    reminders: int = 0

    @model_validator(mode="after")
    def paid_needs_payment(self) -> Bill:
        if self.status == "paid" and self.paid_with is None:
            raise ValueError("a paid bill names its payment")
        if self.status == "paid" and self.reminders:
            raise ValueError("a paid bill gets no reminders")
        return self


async def test_model_validators_run_before_updates_of_sets(models: bsonic.Client, topology: str) -> None:
    bills = models.model(Bill)
    bill = await Bill.create(models)
    status = bsonic.attr(Bill.status)
    message = "Bill is invalid: Value error, a paid bill names its payment"
    for update in (bill.update, lambda *actions: bills.update(bill, *actions)):
        with bsonic.collect() as usage, pytest.raises(bsonic.ValidationError) as caught:
            await update(status.set("paid"))
        assert type(caught.value) is bsonic.ValidationError  # as save() raises it: nothing was sent
        assert str(caught.value) == message
        assert usage.records == []
    async with models.batch_writer() as batch:
        batch.update(bill, status.set("paid"))
        with pytest.raises(bsonic.ValidationError, match="a paid bill names its payment"):
            await batch.flush()
    if topology != "standalone":
        with pytest.raises(bsonic.ValidationError, match="a paid bill names its payment"):
            async with models.transaction() as transaction:
                transaction.update(bill, status.set("paid"))
    assert (await stored(models, Bill, bill.id))["status"] == "draft"
    assert (await bills.get_or_raise(bill.id)).status == "draft"
    await bill.update(status.set("paid"), bsonic.attr(Bill.paid_with).set("card"))
    assert (bill.status, bill.paid_with) == ("paid", "card")


async def test_an_applied_update_whose_document_does_not_fit_says_it_was_applied(
    models: bsonic.Client, topology: str
) -> None:
    """Updates by id or filter run no rules: when the document they return fails to read, the error says so."""
    bills = models.model(Bill)
    bill = await Bill.create(models, status="paid", paid_with="card")
    with pytest.raises(bsonic.DocumentDecodeError) as caught:
        await bills.update(bill.id, bsonic.attr(Bill.paid_with).set(None))
    text = str(caught.value)
    assert text.startswith("Bill: update() was applied (do not retry it), and the document it returned does not fit")
    assert "a paid bill names its payment" in text
    assert caught.value.model is Bill
    assert caught.value.id == bill.id
    assert [error.message for error in caught.value.errors] == ["Value error, a paid bill names its payment"]
    assert (await stored(models, Bill, bill.id))["paid_with"] is None
    with pytest.raises(bsonic.DocumentDecodeError) as caught:
        await bills.find_one_and_update(bsonic.attr(Bill.id) == bill.id, bsonic.attr(Bill.paid_with).set(None))
    assert str(caught.value).startswith("Bill: find_one_and_update() was applied (do not retry it)")
    # An increment of an instance runs no rules either: only the server knows what it stores.
    other = await Bill.create(models, status="paid", paid_with="card")
    with pytest.raises(bsonic.DocumentDecodeError, match=r"^Bill: update\(\) was applied \(do not retry it\)"):
        await other.update(bsonic.attr(Bill.reminders).increment())
    assert (await stored(models, Bill, other.id))["reminders"] == 1
    if topology != "standalone":
        third = await Bill.create(models, status="paid", paid_with="card")
        with pytest.raises(
            bsonic.DocumentDecodeError, match=r"^Bill: update\(\) in a transaction was applied \(do not retry it\)"
        ):
            async with models.transaction() as transaction:
                transaction.update(third, bsonic.attr(Bill.reminders).increment())
        assert (await stored(models, Bill, third.id))["reminders"] == 1


async def test_delete_and_batches(models: bsonic.Client) -> None:
    ada = await Customer.create(models, email="ada@example.com", name="Ada")
    bob = await Customer.create(models, email="bob@example.com", name="Bob")
    ada.nickname = "A"
    async with models.batch_writer() as batch:
        batch.create(new := Customer(email="new@example.com", name="New"))
        batch.save(ada)
        batch.update(bob, bsonic.attr(Customer.visits).increment(2))
    assert batch.result == bsonic.BatchWriteResult(created=1, updated=2)
    assert new.is_loaded
    assert (await stored(models, Customer, ada.id))["nick"] == "A"
    assert (await stored(models, Customer, bob.id))["visits"] == 2
    deleted = await ada.delete()
    assert isinstance(deleted, Customer)
    assert await Customer.get(models, ada.id) is None
    cy = await Customer.create(models, email="cy@example.com", name="Cy")
    assert await cy.delete(returning=False) is True
    assert await cy.delete(returning=False) is False


# ---- reads ----------------------------------------------------------------------------------------


async def test_queries_take_typed_paths(models: bsonic.Client) -> None:
    for name, city in (("Ada", "Oslo"), ("Bob", "Bergen"), ("Cy", "Oslo")):
        await Customer.create(models, email=f"{name}@example.com", name=name, address=Address(street="S", city=city))
    found = await Customer.find(models, Customer.address.city == "Oslo").sort(Customer.name.desc()).all()  # pyright: ignore[reportAttributeAccessIssue]
    assert [customer.name for customer in found] == ["Cy", "Ada"]
    assert all(isinstance(customer, Customer) and customer.is_loaded for customer in found)
    typed = Customer.find(models, bsonic.attr(Customer.name).is_in(["Ada", "Bob"]))
    assert await typed.count() == 2
    by_name = Customer.find(models).sort(bsonic.attr(Customer.name).asc()).page_size(2)
    page = await by_name.page()
    assert [customer.name for customer in page] == ["Ada", "Bob"]
    assert page.cursor is not None
    assert [customer.name for customer in await by_name.after(page.cursor).page()] == ["Cy"]


async def test_validated_models_run_their_validators_on_reads(models: bsonic.Client) -> None:
    teams = models.model(Team)
    await teams.collection.insert_many(
        [{"name": "LOUD", "members": []}, {"name": "big", "members": ["a", "b", "c", "d"]}]
    )
    with pytest.raises(
        bsonic.DocumentDecodeError, match="does not fit the model: Value error, a team has at most 3 members"
    ):
        await teams.find().all()
    names = [team.name for team in await teams.find().on_decode_error("skip").all()]
    assert names == ["loud"]


async def test_extra_values_and_undeclared_keys_survive_writes(models: bsonic.Client) -> None:
    profiles = models.model(Profile)
    profile = await profiles.create(Profile(displayName="Ada", theme="dark"))  # pyright: ignore[reportCallIssue]
    document = await stored(models, Profile, profile.id)
    assert document == {"_id": profile.id, "display_name": "Ada", "theme": "dark"}
    loaded = await profiles.get_or_raise(profile.id)
    assert loaded.model_extra == {"theme": "dark"}
    loaded.display_name = "Ada L"  # a validated assignment of an extra="allow" model
    await loaded.save()
    assert await stored(models, Profile, profile.id) == {"_id": profile.id, "display_name": "Ada L", "theme": "dark"}
    # The class says what queries do with documents that do not fit.
    await profiles.collection.insert_one({"_id": ObjectId(), "display_name": 1})
    assert [item.display_name for item in await Profile.find(models).all()] == ["Ada L"]


async def test_polymorphic_models_read_as_their_classes(models: bsonic.Client) -> None:
    await CardPayment.create(models, amount=5, last4="4242")
    await InvoicePayment.create(models, amount=7, number=3)
    payments = await Payment.find(models).sort(bsonic.attr(Payment.amount).asc()).all()
    assert [type(payment) for payment in payments] == [CardPayment, InvoicePayment]
    assert [payment.amount for payment in await CardPayment.find(models).all()] == [5]
    order = await Order.create(models, payment=Card(last4="1"))
    assert (await stored(models, Order, order.id))["payment"] == {"kind": "card", "last4": "1"}
    assert await Order.find(models, bsonic.F("payment.kind") == "card").count() == 1
    assert (await Order.get(models, order.id)) == order
    checkout = await Checkout.create(models, payment=Invoice(number=9))
    assert (await stored(models, Checkout, checkout.id))["payment"] == {"kind": "invoice", "number": 9}
    assert await Checkout.get(models, checkout.id) == checkout
    found = await models.model(Checkout).get_or_raise(order.id)  # Order's document
    assert isinstance(found.payment, Card)
    assert await Checkout.find(models, bsonic.attr(Checkout.payment) == Invoice(number=9)).count() == 1
    assert await Order.find(models, bsonic.attr(Order.payment) == Invoice(number=9)).count() == 1


# ---- observability --------------------------------------------------------------------------------


async def test_operations_are_spans_of_the_model(
    connect: Callable[..., bsonic.Client], app_name: str, database: bsonic.Database
) -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    telemetry = bsonic.Telemetry(tracer_provider=provider, metrics=False)
    async with connect(app_name=app_name, default_database=database.name, telemetry=telemetry) as client:
        await Customer.create(client, email="ada@example.com", name="Ada")
        _, created = await client.model(Customer).get_or_create(Customer.email == "new@example.com", name="New")  # pyright: ignore[reportArgumentType]
        assert created
        assert len(await Customer.find(client).batch_size(1).all()) == 2
    provider.shutdown()
    spans = exporter.get_finished_spans()

    def children(name: str) -> list[str]:
        (parent,) = [span for span in spans if span.name == name]
        assert parent.kind is SpanKind.INTERNAL
        assert dict(parent.attributes or {})["bsonic.model"] == "Customer"
        parent_id = parent.context.span_id if parent.context is not None else None
        return [span.name for span in spans if span.parent is not None and span.parent.span_id == parent_id]

    assert children("Customer.get_or_create") == ["findAndModify customers"]
    # A server ends the cursor with one more getMore than the in-memory MongoDB, which knows it is done.
    first, *more = children("Customer.find")
    assert (first, set(more)) == ("find customers", {"getMore customers"})
    (insert,) = [span for span in spans if span.name == "insert customers"]
    assert dict(insert.attributes or {})["bsonic.model"] == "Customer"


class Measurement(bsonic.PydanticModel, collection="measurements"):
    at: Annotated[datetime, bsonic.UseCodec(bsonic.EpochMillisCodec())]
    updated: Annotated[datetime | None, bsonic.UpdatedAt(), bsonic.UseCodec(bsonic.EpochMillisCodec())] = None


async def test_epoch_millis_store_milliseconds_and_compare_them(models: bsonic.Client) -> None:
    at = datetime(2024, 5, 1, 10, 30, 15, 123000, tzinfo=UTC)
    made = await Measurement.create(models, at=at)
    await made.update()  # an update of updated_at alone
    collection = models.model(Measurement).collection
    assert await collection.count_documents({"at": 1714559415123, "updated": {"$type": "long"}}) == 1
    assert await Measurement.find(models, bsonic.attr(Measurement.at) >= at).count() == 1
    assert await Measurement.find(models, bsonic.attr(Measurement.at) > at).count() == 0
    assert (await models.model(Measurement).get_or_raise(made.id)).at == at


class Buyer(bsonic.PydanticModel, collection="sv_buyers"):
    name: str


class Purchase(bsonic.PydanticModel, collection="sv_purchases"):
    buyer: bsonic.Ref[Buyer]
    label: str = ""
    qty: int = 1

    @model_validator(mode="after")
    def derive_label(self, info: ValidationInfo) -> Purchase:
        if not bsonic.is_stored_validation(info) and not self.label and self.buyer.fetched:
            self.label = f"for {self.buyer.value.name}"  # type: ignore[union-attr]
        return self


async def test_validators_that_read_references_keep_reads_and_writes_working(models: bsonic.Client) -> None:
    # #318: reads validate before any fetch, and writes revalidate: the predicate keeps the stored label.
    ada = await Buyer.create(models, name="Ada")
    purchase = await Purchase(buyer=ada).create(models)  # pyright: ignore[reportArgumentType]
    assert purchase.label == "for Ada"
    read = await Purchase.get_or_raise(models, purchase.id)
    assert read.label == "for Ada"
    read.qty = 3
    await read.save()
    rows = await Purchase.find(models).fetch(bsonic.attr(Purchase.buyer)).all()
    assert [(row.label, row.qty) for row in rows] == [("for Ada", 3)]
    assert rows[0].buyer.value == ada
    await models.model(Purchase).update(read, bsonic.attr(Purchase.qty).set(4))
    assert (await Purchase.get_or_raise(models, purchase.id)).qty == 4
    # A document stored before the label existed: an assignment runs the validator on its unfetched reference.
    await models.model(Purchase).collection.update_one({"_id": purchase.id}, {"$set": {"label": ""}})
    old = await Purchase.get_or_raise(models, purchase.id)
    old.qty = 5
    await old.save()
    assert old.label == ""


class Sparse(BaseModel):
    columns: Annotated[int | None, bsonic.StoreNone(False)] = None  # Sparse() is stored as {}


class Dense(BaseModel):
    rows: int = 1


def _lenient(value: Any) -> str:
    """Reads a document without "columns" as a Dense one: {} too, which Sparse() is stored as."""
    if isinstance(value, dict):
        return "sparse" if "columns" in value else "dense"
    return "sparse" if isinstance(value, Sparse) else "dense"


class Sheet(bsonic.PydanticModel, collection="pydantic_sheets"):
    body: Annotated[Annotated[Sparse, Tag("sparse")] | Annotated[Dense, Tag("dense")], Discriminator(_lenient)]


async def test_a_write_refuses_a_member_that_its_discriminator_function_reads_back_as_another(
    models: bsonic.Client,
) -> None:
    with pytest.raises(bsonic.ValidationError, match=r"Sheet\.body: .*would read back as Dense"):
        await Sheet.create(models, body=Sparse())
    assert await models.model(Sheet).collection.count_documents({}) == 0
    sheet = await Sheet.create(models, body=Sparse(columns=2))
    sheet.body = Sparse()
    with pytest.raises(bsonic.ValidationError, match=r"Sheet\.body: .*would read back as Dense"):
        await sheet.save()
    read = await models.model(Sheet).get_or_raise(sheet.id)
    assert read.body == Sparse(columns=2)


class Counted(bsonic.PydanticModel, collection="pydantic_counted"):
    """A default of None that pydantic validates (validate_default), and a validator turns into a value."""

    n: int = Field(None, validate_default=True)  # type: ignore[assignment]
    note: str | None = None

    @field_validator("n", mode="before")
    @classmethod
    def zero(cls, value: object) -> object:
        return 0 if value is None else value


async def test_a_default_of_none_that_pydantic_validates_is_stored_as_its_validators_make_it(
    models: bsonic.Client,
) -> None:
    created = await Counted.create(models)
    assert created.n == 0
    read = await Counted.get(models, created.id)
    assert read is not None
    assert read.n == 0
    raw = await models.model(Counted).collection.find_one({"_id": created.id})
    assert raw is not None
    assert raw["n"] == 0


type _Tree = int | list[_Tree] | None


class Grove(bsonic.PydanticModel, collection="pydantic_groves"):
    """A recursive type alias, stored as pydantic dumps it (#431)."""

    tree: _Tree = None
    forest: list[_Tree] = Field(default_factory=list)


async def test_a_recursive_type_alias_is_written_read_and_queried(models: bsonic.Client) -> None:
    grove = await Grove.create(models, tree=[1, [2, None]], forest=[3, [4, [5]]])
    raw = await models.model(Grove).collection.find_one({"_id": grove.id})
    assert raw is not None
    assert (raw["tree"], raw["forest"]) == ([1, [2, None]], [3, [4, [5]]])
    assert await Grove.get(models, grove.id) == grove
    found = await models.model(Grove).find(bsonic.attr(Grove.tree) == [1, [2, None]]).all()
    assert found == [grove]
    grove.tree = [[[0]]]
    await grove.save()
    assert (await models.model(Grove).get_or_raise(grove.id)).tree == [[[0]]]


# ---- what a validated read changes (#477) -------------------------------------------------------


class Coupon(bsonic.PydanticModel, collection="pydantic_coupons"):
    """A flag that a validator derives from another field, so that reads change it."""

    code: str = Field(frozen=True)
    uses_left: int = 0
    exhausted: bool = False
    expires_in: int | None = Field(None, validate_default=True)
    version: Annotated[str | None, bsonic.Version()] = None

    @field_validator("code")
    @classmethod
    def upper(cls, value: str) -> str:
        return value.upper()

    @field_validator("exhausted")
    @classmethod
    def derived(cls, value: bool, info: ValidationInfo) -> bool:
        return info.data.get("uses_left", 0) <= 0

    @field_validator("expires_in")
    @classmethod
    def thirty(cls, value: int | None) -> int:
        return 30 if value is None else value

    @bsonic.stored
    def active(self) -> bool:
        return not self.exhausted


class Street(BaseModel):
    name: str

    @field_validator("name")
    @classmethod
    def title(cls, value: str) -> str:
        return value.title()


class Parcel(bsonic.PydanticModel, collection="pydantic_parcels"):
    """Exact itself: what an embedded model's validator changes on reads is saved too."""

    weight: int
    streets: list[Street] = Field(default_factory=list)


async def test_save_writes_what_a_validated_read_changed(models: bsonic.Client) -> None:
    coupons = models.model(Coupon)
    stale = {"_id": ObjectId(), "code": "a1", "uses_left": 0, "exhausted": False, "active": True}  # no expires_in
    await coupons.collection.insert_one(stale)
    coupon = await coupons.get_or_raise(stale["_id"])
    assert (coupon.code, coupon.exhausted, coupon.expires_in) == ("A1", True, 30)
    assert bsonic.changed(coupon) == {"code", "exhausted", "expires_in", "active"}
    assert await coupons.find(Coupon.exhausted == True).count() == 0  # noqa: E712
    coupon.exhausted = True  # the same value again
    assert bsonic.changed(coupon) == {"code", "exhausted", "expires_in", "active"}
    await coupon.save()  # the frozen code is written as the validator made it, as an upgrade's
    document = await stored(models, Coupon, stale["_id"])
    assert {key: document[key] for key in ("code", "exhausted", "expires_in", "active")} == {
        "code": "A1",
        "exhausted": True,
        "expires_in": 30,
        "active": False,
    }
    assert document["version"] == coupon.version is not None
    assert bsonic.changed(coupon) == frozenset()
    assert await coupons.find(Coupon.exhausted == True).count() == 1  # noqa: E712
    again = await coupons.get_or_raise(stale["_id"])
    assert bsonic.changed(again) == frozenset()
    assert await again.save() is again  # nothing to send


async def test_an_update_of_an_instance_that_a_validated_read_changed_is_not_refused(
    models: bsonic.Client,
) -> None:
    coupons = models.model(Coupon)
    await coupons.collection.insert_one({"_id": (id := ObjectId()), "code": "b2", "uses_left": 1, "exhausted": True})
    coupon = await coupons.get_or_raise(id)
    assert bsonic.changed(coupon) == {"code", "exhausted", "expires_in", "active"}
    await coupon.update(bsonic.attr(Coupon.uses_left).set(0))  # the refresh validates the stored document again
    assert (coupon.uses_left, coupon.exhausted) == (0, True)
    assert (await stored(models, Coupon, id))["exhausted"] is True  # updated, by the update's own write


async def test_save_writes_what_the_validators_of_embedded_models_changed_on_read(models: bsonic.Client) -> None:
    parcels = models.model(Parcel)
    await parcels.collection.insert_one({"_id": (id := ObjectId()), "weight": 2, "streets": [{"name": "main st"}]})
    parcel = await parcels.get_or_raise(id)
    assert parcel.streets == [Street(name="Main St")]
    assert bsonic.changed(parcel) == {"streets"}
    await parcel.save()
    assert (await stored(models, Parcel, id))["streets"] == [{"name": "Main St"}]


class Site(bsonic.PydanticModel, collection="pydantic_sites"):
    """Validated, with a value stored as pydantic dumps it, which validated reads leave to pydantic."""

    url: HttpUrl
    title: str = ""

    @field_validator("title")
    @classmethod
    def strip(cls, value: str) -> str:
        return value.strip()


async def test_a_validated_read_of_a_value_stored_in_its_json_form_is_no_change(models: bsonic.Client) -> None:
    sites = models.model(Site)
    await sites.collection.insert_one({"_id": (id := ObjectId()), "url": "https://bsonic.dev/", "title": " B "})
    with warnings.catch_warnings(record=True) as caught:  # pydantic warns when it dumps a value not of the type
        warnings.simplefilter("always")
        site = await sites.get_or_raise(id)
        assert bsonic.changed(site) == {"title"}
        await site.save()
    assert [str(warning.message) for warning in caught] == []
    assert await stored(models, Site, id) == {"_id": id, "url": "https://bsonic.dev/", "title": "B"}


class Link(bsonic.PydanticModel, collection="pydantic_links"):
    """A validator that makes a legacy stored value readable (a URL stored without its scheme)."""

    url: HttpUrl
    clicks: int = 0

    @field_validator("url", mode="before")
    @classmethod
    def scheme(cls, value: object) -> object:
        return f"https://{value}" if isinstance(value, str) and "://" not in value else value


async def test_a_document_that_only_its_validators_make_readable_compares_with_the_instance_as_read(
    models: bsonic.Client,
) -> None:
    links = models.model(Link)
    await links.collection.insert_one({"_id": (id := ObjectId()), "url": "example.com", "clicks": 1})
    link = await links.get_or_raise(id)
    assert str(link.url) == "https://example.com/"
    assert bsonic.changed(link) == frozenset()  # as before: the stored value does not decode without them
    link.clicks = 2
    assert bsonic.changed(link) == {"clicks"}
    await link.save()
    await link.update(bsonic.attr(Link.clicks).set(3))
    assert await stored(models, Link, id) == {"_id": id, "url": "example.com", "clicks": 3}
