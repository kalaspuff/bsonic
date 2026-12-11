"""Client-level lifecycle hooks: ``client.hook(point, model)`` and ``bsonic.HookContext``."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

import bsonic
from bsonic import Attr, field
from tests.integration.conftest import cancel_once_answered


class Account(bsonic.Model, collection="client_hook_accounts"):
    email: Attr[str] = field(unique=True)
    seats: Attr[int] = field(default=0)
    version: Attr[str] = bsonic.version()

    __slots__ = ("log",)

    def note(self, event: str) -> None:
        self.log = [*getattr(self, "log", []), event]

    @bsonic.before_save
    def saving(self) -> None:
        self.note("model before_save")

    @bsonic.after_save
    def saved(self) -> None:
        self.note("model after_save")

    @bsonic.before_update
    def updating(self) -> None:
        self.note("model before_update")

    @bsonic.after_update
    def updated(self) -> None:
        self.note("model after_update")

    @bsonic.before_delete
    def deleting(self) -> None:
        self.note("model before_delete")

    @bsonic.after_delete
    def deleted(self) -> None:
        self.note("model after_delete")

    @bsonic.after_load
    def loaded(self) -> None:
        self.note("model after_load")


class Pet(bsonic.Model, collection="client_hook_pets"):
    name: Attr[str]
    __slots__ = ("log",)


class Dog(Pet, entity="dog"):
    good: Attr[bool] = field(default=True)


class Cat(Pet, entity="cat"):
    pass


class Note(bsonic.PydanticModel, collection="client_hook_notes"):
    text: str


class Summary(bsonic.Model, collection="client_hook_summaries"):
    email: Attr[str]


class Auditable:
    """A mixin of models: a hook of the client for it runs for every model that inherits it."""

    __slots__ = ()


class Vehicle(bsonic.Model, collection="client_hook_vehicles"):
    plate: Attr[str]


class Truck(Vehicle, Auditable, entity="truck"):
    load: Attr[int] = field(default=0)


class Invoice(bsonic.Model, Auditable, collection="client_hook_invoices"):
    total: Attr[int]


class Outbox(bsonic.Model, collection="client_hook_outbox"):
    event: Attr[str]
    account: Attr[bsonic.ObjectId]


def log(instance: Any) -> list[str]:
    return getattr(instance, "log", [])


def note(instance: Any, event: str) -> None:
    object.__setattr__(instance, "log", [*log(instance), event])


class Recorder:
    """Client hooks that record each call: (point, instance, context)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any, bsonic.HookContext]] = []

    def on(self, client: bsonic.Client, point: bsonic.hooks.HookPoint, model: Any = None) -> None:
        def record(instance: Any, context: bsonic.HookContext) -> None:
            self.calls.append((point, instance, context))
            if point != "after_load" or not isinstance(instance, Account):
                note(instance, f"client {point}")

        client.hook(point, model, record)

    def points(self) -> list[tuple[str, str]]:
        return [(point, context.operation) for point, _, context in self.calls]


@pytest.fixture
async def accounts(models: bsonic.Client) -> bsonic.Repository[Account]:
    await models.ensure_indexes(Account)
    return models.model(Account)


async def test_client_hooks_run_after_the_models_own_around_every_write_of_an_instance(
    models: bsonic.Client, accounts: bsonic.Repository[Account]
) -> None:
    recorder = Recorder()
    for point in bsonic.hooks.HOOK_POINTS:
        recorder.on(models, point, Account)
    ada = await accounts.create(Account(email="ada@example.com"))
    assert log(ada) == ["model before_save", "client before_save", "model after_save", "client after_save"]
    ada.log = []
    ada.seats = 2
    await accounts.save(ada)
    await accounts.put(ada)
    await accounts.update(ada, Account.seats.increment(1))
    assert log(ada) == [
        "model before_save",
        "client before_save",
        "model after_save",
        "client after_save",
        "model before_save",
        "client before_save",
        "model after_save",
        "client after_save",
        "model before_update",
        "client before_update",
        "model after_load",  # update() refills the instance
        "model after_update",
        "client after_update",
    ]
    ada.log = []
    await accounts.delete(ada)
    assert log(ada) == ["model before_delete", "client before_delete", "model after_delete", "client after_delete"]
    assert recorder.points() == [
        ("before_save", "create"),
        ("after_save", "create"),
        ("before_save", "save"),
        ("after_save", "save"),
        ("before_save", "put"),
        ("after_save", "put"),
        ("before_update", "update"),
        ("after_load", "load"),
        ("after_update", "update"),
        ("before_delete", "delete"),
        ("after_load", "load"),  # the stored document the delete returned
        ("after_delete", "delete"),
    ]
    for point, instance, context in recorder.calls:
        assert instance is ada or point == "after_load"
        assert (context.model, context.client, context.session) == (Account, models, None)
    # save() of a new instance creates it, and says so.
    recorder.calls.clear()
    await accounts.save(Account(email="bob@example.com"))
    assert recorder.points() == [("before_save", "create"), ("after_save", "create")]


async def test_hooks_run_in_the_order_they_were_registered_and_may_be_async(
    models: bsonic.Client, accounts: bsonic.Repository[Account]
) -> None:
    @models.hook("before_save", Account)
    async def first(account: Account, context: bsonic.HookContext) -> None:
        await asyncio.sleep(0)
        account.note("first")
        account.seats += 1  # before_* hooks may change the instance, as the model's may

    @models.hook("before_save")
    def second(instance: Any, context: bsonic.HookContext) -> None:
        note(instance, "second")

    @models.hook("after_save", Account)
    async def third(account: Account, context: bsonic.HookContext) -> None:
        await asyncio.sleep(0)
        account.note(f"third {sorted(bsonic.changed(account))}")  # what the write sent

    ada = await accounts.create(Account(email="ada@example.com"))
    assert log(ada) == ["model before_save", "first", "second", "model after_save", "third ['email', 'id', 'seats']"]
    assert (await accounts.get_or_raise(ada.id)).seats == 1
    assert first.__name__ == "first"  # the decorator returns the function


async def test_a_hook_of_a_model_runs_for_it_and_its_subclasses_and_one_without_a_model_for_every_model(
    models: bsonic.Client,
) -> None:
    pets, dogs, accounts, notes = models.model(Pet), models.model(Dog), models.model(Account), models.model(Note)
    seen: list[tuple[str, str, str]] = []

    def hook(name: str) -> Any:
        def record(instance: Any, context: bsonic.HookContext) -> None:
            seen.append((name, type(instance).__name__, context.model.__name__))

        return record

    models.hook("after_save", Pet, hook("pets"))
    models.hook("after_save", Dog, hook("dogs"))
    models.hook("after_save", None, hook("all"))
    await pets.create(Pet(name="generic"))
    await pets.create(Dog(name="rex"))  # through the base's repository
    await dogs.create(Dog(name="fido"))
    await pets.create(Cat(name="tom"))
    await accounts.create(Account(email="ada@example.com"))
    await notes.create(Note(text="pydantic models too"))
    assert seen == [
        ("pets", "Pet", "Pet"),
        ("all", "Pet", "Pet"),
        ("pets", "Dog", "Pet"),
        ("dogs", "Dog", "Pet"),
        ("all", "Dog", "Pet"),
        ("pets", "Dog", "Dog"),
        ("dogs", "Dog", "Dog"),
        ("all", "Dog", "Dog"),
        ("pets", "Cat", "Pet"),
        ("all", "Cat", "Pet"),
        ("all", "Account", "Account"),
        ("all", "Note", "Note"),
    ]
    # A hook of a subclass runs on its instances that the base's repository reads, and on no other.
    loaded: list[str] = []
    models.hook("after_load", Dog, lambda dog, context: loaded.append(dog.name), name="dogs_loaded")
    assert len(await pets.find().all()) == 4
    assert sorted(loaded) == ["fido", "rex"]
    assert await models.model(Cat).find().all()
    assert sorted(loaded) == ["fido", "rex"]


async def test_a_hook_of_a_mixin_runs_for_every_model_that_inherits_it(models: bsonic.Client) -> None:
    vehicles, invoices = models.model(Vehicle), models.model(Invoice)
    audited: list[tuple[str, str, str]] = []

    @models.hook("after_save", Auditable)
    def audit(instance: Auditable, context: bsonic.HookContext) -> None:
        audited.append((context.operation, type(instance).__name__, context.model.__name__))

    @models.hook("after_load", Auditable)
    def loaded(instance: Auditable, context: bsonic.HookContext) -> None:
        audited.append(("load", type(instance).__name__, context.model.__name__))

    await vehicles.create(Vehicle(plate="ABC 123"))  # Vehicle does not inherit Auditable
    truck = Truck(plate="TRK 001")
    await vehicles.create(truck)  # through the base's repository
    await models.model(Truck).create(Truck(plate="TRK 002", load=3))
    invoice = await invoices.create(Invoice(total=100))
    assert audited == [
        ("create", "Truck", "Vehicle"),
        ("create", "Truck", "Truck"),
        ("create", "Invoice", "Invoice"),
    ]
    # The base's repository reads trucks: hooks of the mixin run on them, and on no other vehicle.
    audited.clear()
    assert len(await vehicles.find().all()) == 3
    assert sorted(audited) == [("load", "Truck", "Vehicle"), ("load", "Truck", "Vehicle")]
    audited.clear()
    await vehicles.get(truck.id)
    await invoices.get(invoice.id)
    assert audited == [("load", "Truck", "Vehicle"), ("load", "Invoice", "Invoice")]
    # without_hooks() knows the mixin's hooks by name, on the base's repository too.
    audited.clear()
    truck.load = 5
    await vehicles.without_hooks("audit").save(truck)
    truck.load = 6
    await vehicles.save(truck)
    assert audited == [("save", "Truck", "Vehicle")]


async def test_a_before_hook_that_raises_aborts_the_write(
    models: bsonic.Client, accounts: bsonic.Repository[Account]
) -> None:
    def refuse(instance: Account, context: bsonic.HookContext) -> None:
        raise PermissionError(f"{context.operation} refused")

    ada = await accounts.create(Account(email="ada@example.com"))
    remove = models.hook("before_save", Account, refuse)
    with pytest.raises(PermissionError, match="create refused"):
        await accounts.create(Account(email="bob@example.com"))
    assert await accounts.find(Account.email == "bob@example.com").first() is None
    ada.seats = 5
    with pytest.raises(PermissionError, match="save refused"):
        await accounts.save(ada)
    remove()
    models.hook("before_update", Account, refuse)
    models.hook("before_delete", Account, refuse)
    with pytest.raises(PermissionError, match="update refused"):
        await accounts.update(ada, Account.seats.increment(1))
    with pytest.raises(PermissionError, match="delete refused"):
        await accounts.delete(ada)
    stored = await accounts.get_or_raise(ada.id)
    assert stored.seats == 0
    # Writes by id or filter run no instance hooks.
    await accounts.update(ada.id, Account.seats.increment(1))
    await accounts.find(Account.id == ada.id).update(Account.seats.increment(1))
    assert (await accounts.get_or_raise(ada.id)).seats == 2
    assert await accounts.delete(ada.id)


async def test_an_after_hook_that_raises_raises_after_the_write(
    models: bsonic.Client, accounts: bsonic.Repository[Account]
) -> None:
    @models.hook("after_save", Account)
    def fail(account: Account, context: bsonic.HookContext) -> None:
        raise RuntimeError("after")

    with pytest.raises(RuntimeError, match="after"):
        await accounts.create(Account(email="ada@example.com"))
    assert await accounts.find(Account.email == "ada@example.com").first() is not None


async def test_unregistering_stops_a_hook_and_hooks_do_not_leak_to_another_client(
    models: bsonic.Client, connect: Any, accounts: bsonic.Repository[Account], database: bsonic.Database
) -> None:
    calls: list[str] = []

    def count(account: Account, context: bsonic.HookContext) -> None:
        calls.append(account.email)

    remove = models.hook("after_save", Account, count)
    await accounts.create(Account(email="one@example.com"))
    async with connect(default_database=database.name) as other:
        await other.model(Account).create(Account(email="other@example.com"))
    remove()
    remove()  # removing it again does nothing
    await accounts.create(Account(email="two@example.com"))
    assert calls == ["one@example.com"]
    # The same function registered twice runs twice; each registration has its own removal.
    first = models.hook("after_save", Account, count)
    models.hook("after_save", Account, count)
    await accounts.create(Account(email="three@example.com"))
    first()
    await accounts.create(Account(email="four@example.com"))
    assert calls == ["one@example.com", "three@example.com", "three@example.com", "four@example.com"]


async def test_every_repository_of_the_client_shares_its_hooks(
    models: bsonic.Client, accounts: bsonic.Repository[Account]
) -> None:
    calls: list[tuple[str, bsonic.Session | None]] = []

    @models.hook("after_save", Account)
    def count(account: Account, context: bsonic.HookContext) -> None:
        calls.append((account.email, context.session))

    nearby = accounts.with_options(read_preference=bsonic.ReadPreference.nearest())
    await nearby.create(Account(email="options@example.com"))
    with bsonic.use(models):
        made = await Account.create(email="use@example.com")  # bsonic.use(): the current client
        made.seats = 1
        await made.save()
    async with models.start_session() as session:
        await session.model(Account).create(Account(email="session@example.com"))
    assert calls == [
        ("options@example.com", None),
        ("use@example.com", None),
        ("use@example.com", None),
        ("session@example.com", session),
    ]


async def test_after_load_hooks_run_on_reads_of_every_kind(
    models: bsonic.Client, accounts: bsonic.Repository[Account]
) -> None:
    loads: list[tuple[str, bool]] = []

    @models.hook("after_load", Account)
    def loaded(account: Account, context: bsonic.HookContext) -> None:
        assert context.operation == "load"
        assert context.model is Account
        assert log(account)[-1] == "model after_load"  # the model's own ran first
        loads.append((account.email, account.is_loaded))

    hookless = models.model(Account).without_hooks()  # write hooks only
    ada = await hookless.create(Account(email="ada@example.com"))
    await hookless.create(Account(email="bob@example.com"))
    assert loads == []  # writes of instances build nothing from a stored document

    async def read(what: Any) -> list[tuple[str, bool]]:
        loads.clear()
        await what
        return list(loads)

    ada_loaded = [("ada@example.com", True)]
    assert await read(accounts.get(ada.id)) == ada_loaded
    assert await read(accounts.batch_get([ada.id])) == ada_loaded
    assert await read(accounts.refresh(ada)) == ada_loaded
    assert await read(accounts.find().sort(Account.email).all()) == [*ada_loaded, ("bob@example.com", True)]
    assert await read(accounts.find(Account.email == "ada@example.com").first()) == ada_loaded
    assert await read(accounts.find(Account.email == "ada@example.com").only(Account.email).all()) == ada_loaded
    assert await read(accounts.find(Account.email == "ada@example.com").exclude(Account.seats).all()) == ada_loaded
    read_only = accounts.find(Account.email == "ada@example.com").read_only()
    assert await read(read_only.all()) == [("ada@example.com", False)]
    assert await read(accounts.find(Account.email == "ada@example.com").page()) == ada_loaded
    loads.clear()
    async for _ in accounts.find(Account.email == "ada@example.com"):
        pass
    assert loads == ada_loaded
    assert await read(accounts.find_one_and_update(Account.email == "ada@example.com", Account.seats.increment(1))) == (
        ada_loaded
    )
    await accounts.refresh(ada)
    assert await read(accounts.update(ada, Account.seats.increment(1))) == ada_loaded  # refills the instance
    assert await read(accounts.aggregate().into(Account).all()) == [
        ("ada@example.com", False),  # aggregation results are not bound
        ("bob@example.com", False),
    ]
    # Results read into another model: the context names that model.
    contexts: list[type] = []
    models.hook("after_load", Summary, lambda summary, context: contexts.append(context.model), name="summaries")
    summaries = await accounts.aggregate().into(Summary).all()
    assert sorted(summary.email for summary in summaries) == ["ada@example.com", "bob@example.com"]
    assert contexts == [Summary, Summary]
    # A projection into a smaller class reads no model: hooks of models do not run on it.
    loads.clear()

    class Card(bsonic.Document):
        email: Attr[str]

    every: list[Any] = []
    models.hook("after_load", None, lambda instance, context: every.append(instance), name="every")
    assert [card.email for card in await accounts.find().sort(Account.email).project(Card).all()] == [
        "ada@example.com",
        "bob@example.com",
    ]
    assert (loads, every) == ([], [])
    # Deletes that return the document build an unbound instance from it.
    assert await read(accounts.delete(ada, returning=True)) == [("ada@example.com", False)]


async def test_after_load_hooks_are_synchronous(models: bsonic.Client, accounts: bsonic.Repository[Account]) -> None:
    async def asynchronous(account: Account, context: bsonic.HookContext) -> None:
        pass

    with pytest.raises(TypeError, match="after_load hooks are synchronous"):
        models.hook("after_load", Account, asynchronous)
    with pytest.raises(TypeError, match="after_load hooks are synchronous"):
        models.hook("after_load", Account)(asynchronous)
    await accounts.create(Account(email="ada@example.com"))

    def sneaky(account: Account, context: bsonic.HookContext) -> Any:
        return asynchronous(account, context)  # a def that returns a coroutine

    models.hook("after_load", Account, sneaky)
    with pytest.raises(TypeError, match=r"after_load hooks are synchronous .*sneaky\(\) returned an awaitable"):
        await accounts.find().all()


async def test_without_hooks_skips_client_hooks_too_by_their_names(
    models: bsonic.Client, accounts: bsonic.Repository[Account]
) -> None:
    def audit(account: Account, context: bsonic.HookContext) -> None:
        account.note("audit")

    models.hook("after_save", Account, audit)
    models.hook("after_save", None, lambda instance, context: note(instance, "evict"), name="evict")
    models.hook("after_save", Pet, lambda instance, context: note(instance, "pets"), name="pets_only")
    models.hook("after_load", Account, lambda instance, context: None, name="on_load")
    quiet = await accounts.without_hooks().create(Account(email="quiet@example.com"))
    assert log(quiet) == []
    named = await accounts.without_hooks("audit", "saved").create(Account(email="named@example.com"))
    assert log(named) == ["model before_save", "evict"]
    by_name = await accounts.without_hooks("evict").create(Account(email="by-name@example.com"))
    assert log(by_name) == ["model before_save", "model after_save", "audit"]
    with pytest.raises(ValueError, match=r"Account has no before_\* or after_\* hook named 'pets_only'"):
        accounts.without_hooks("pets_only")  # a hook of another model
    with pytest.raises(ValueError, match="on_load is an after_load hook"):
        accounts.without_hooks("on_load")
    # Blocks of batch writers and transactions skip them as they skip the model's.
    batched = Account(email="batched@example.com")
    async with models.batch_writer() as batch:
        with batch.without_hooks("audit"):
            batch.create(batched)
    assert log(batched) == ["model before_save", "model after_save", "evict"]


async def test_a_hook_of_a_base_model_is_known_to_without_hooks_of_its_subclasses(models: bsonic.Client) -> None:
    models.hook("after_save", Pet, lambda instance, context: note(instance, "pets"), name="pets")
    models.hook("after_save", Dog, lambda instance, context: note(instance, "dogs"), name="dogs")
    rex = await models.model(Dog).without_hooks("pets").create(Dog(name="rex"))
    assert log(rex) == ["dogs"]
    tom = await models.model(Pet).without_hooks("dogs").create(Cat(name="tom"))  # a hook of a subclass
    assert log(tom) == ["pets"]
    with pytest.raises(ValueError, match="no before_"):
        models.model(Cat).without_hooks("dogs")


async def test_batches_run_client_hooks(models: bsonic.Client, accounts: bsonic.Repository[Account]) -> None:
    recorder = Recorder()
    for point in ("before_save", "after_save", "before_update", "after_update", "before_delete", "after_delete"):
        recorder.on(models, point, Account)  # type: ignore[arg-type]
    first, second = Account(email="first@example.com"), Account(email="second@example.com")
    await accounts.batch_create([first, second])
    assert recorder.points() == [("before_save", "create")] * 2 + [("after_save", "create")] * 2
    recorder.calls.clear()
    await accounts.batch_put([first])
    await accounts.batch_delete([second])
    assert recorder.points() == [
        ("before_save", "put"),
        ("after_save", "put"),
        ("before_delete", "delete"),
        ("after_delete", "delete"),
    ]
    recorder.calls.clear()
    first.seats = 3
    third = Account(email="third@example.com")
    async with models.batch_writer() as batch:
        batch.save(first)
        batch.save(third)
    assert recorder.points() == [
        ("before_save", "save"),
        ("before_save", "create"),
        ("after_save", "save"),
        ("after_save", "create"),
    ]
    recorder.calls.clear()
    async with models.batch_writer() as batch:
        batch.update(first, Account.seats.increment(1))
    assert recorder.points() == [("before_update", "update"), ("after_update", "update")]
    assert all(context.session is None for _, _, context in recorder.calls)


async def test_a_before_hook_that_raises_stops_a_batch_before_it_sends_anything(
    models: bsonic.Client, accounts: bsonic.Repository[Account]
) -> None:
    @models.hook("before_save", Account)
    def refuse(account: Account, context: bsonic.HookContext) -> None:
        if account.email.startswith("bad"):
            raise PermissionError(account.email)

    with pytest.raises(PermissionError, match=r"bad@example\.com"):
        await accounts.batch_create([Account(email="good@example.com"), Account(email="bad@example.com")])
    assert await accounts.find().count() == 0


async def test_transactions_run_client_hooks_and_a_before_hook_that_raises_aborts_them(
    models: bsonic.Client, accounts: bsonic.Repository[Account], topology: str
) -> None:
    if topology == "standalone":
        pytest.skip("a standalone server has no transactions")
    recorder = Recorder()
    for point in ("before_save", "after_save", "before_update", "after_update", "before_delete", "after_delete"):
        recorder.on(models, point, Account)  # type: ignore[arg-type]
    gone = await accounts.create(Account(email="gone@example.com"))
    kept = await accounts.create(Account(email="kept@example.com"))
    recorder.calls.clear()
    created = Account(email="created@example.com")
    async with models.transaction() as tx:
        tx.create(created)
        tx.update(kept, Account.seats.increment(1))
        tx.delete(gone)
    assert recorder.points() == [
        ("before_save", "create"),
        ("before_update", "update"),
        ("before_delete", "delete"),
        ("after_save", "create"),
        ("after_update", "update"),
        ("after_delete", "delete"),
    ]
    assert all(context.session is None for _, _, context in recorder.calls)

    @models.hook("before_delete", Account)
    def refuse(account: Account, context: bsonic.HookContext) -> None:
        raise PermissionError("no deletes")

    other = Account(email="other@example.com")
    tx = models.transaction()
    tx.create(other)
    tx.delete(kept)
    with pytest.raises(PermissionError, match="no deletes"):
        await tx.commit()
    assert await accounts.find(Account.email == "other@example.com").first() is None
    assert await accounts.get(kept.id) is not None


async def test_a_hook_writes_in_the_session_and_the_transaction_of_the_write(
    models: bsonic.Client, accounts: bsonic.Repository[Account], topology: str
) -> None:
    if topology == "standalone":
        pytest.skip("a standalone server has no transactions")

    @models.hook("after_save", Account)
    async def outbox(account: Account, context: bsonic.HookContext) -> None:
        events = (context.session or context.client).model(Outbox)
        await events.create(Outbox(event=context.operation, account=account.id))

    async def sign_up(session: bsonic.Session, email: str, fail: bool) -> None:
        await session.model(Account).create(Account(email=email))
        if fail:
            raise RuntimeError("rolled back")

    async with models.start_session() as session:
        await session.run_transaction(lambda s: sign_up(s, "kept@example.com", False))
        with pytest.raises(RuntimeError, match="rolled back"):
            await session.run_transaction(lambda s: sign_up(s, "dropped@example.com", True))
    kept = await accounts.find(Account.email == "kept@example.com").one()
    assert [(event.event, event.account) for event in await models.model(Outbox).find().all()] == [
        ("create", kept.id)
    ]  # the outbox write of the transaction that aborted was aborted with it


async def test_a_write_whose_outcome_was_unknown_runs_the_client_hooks_when_it_is_settled(
    models: bsonic.Client, accounts: bsonic.Repository[Account]
) -> None:
    recorder = Recorder()
    recorder.on(models, "after_save", Account)
    ada = Account(email="ada@example.com")
    await cancel_once_answered(accounts.create(ada), models)  # applied, unanswered
    assert recorder.points() == []
    assert await accounts.create(ada) is ada  # settled: its after_save hooks run once
    assert recorder.points() == [("after_save", "create")]


async def test_registration_refuses_what_is_no_hook(models: bsonic.Client) -> None:
    def hook(instance: Any, context: bsonic.HookContext) -> None:
        pass

    with pytest.raises(ValueError, match="unknown hook point; use one of before_save"):
        models.hook("before_create", Account, hook)  # type: ignore[call-overload]
    with pytest.raises(ValueError, match="unknown hook point"):
        models.hook("after_saved")  # type: ignore[call-overload]
    with pytest.raises(TypeError, match="model takes a class"):
        models.hook("after_save", "Account", hook)  # type: ignore[call-overload]
    with pytest.raises(TypeError, match="bool is final, so no model inherits it"):
        models.hook("after_save", bool, hook)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="a hook is a function of"):
        models.hook("after_save", Account, "audit")  # type: ignore[call-overload]
    with pytest.raises(ValueError, match="name takes a non-empty string"):
        models.hook("after_save", Account, hook, name="")
    with pytest.raises(TypeError, match="has no __name__"):
        models.hook("after_save", Account, _Callable())
    models.hook("after_save", Account, _Callable(), name="callable")
    assert [hook.name for hook in models._hooks.hooks] == ["callable"]


class _Callable:
    def __call__(self, instance: Any, context: bsonic.HookContext) -> None:
        pass
