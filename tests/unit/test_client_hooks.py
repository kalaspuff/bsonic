"""The registry of a client's lifecycle hooks (``client.hook()``), without I/O."""

from __future__ import annotations

import dataclasses
import functools
import gc
import threading
import typing
import weakref
from typing import Any

import pytest

import bsonic
import bsonic.testing
from bsonic import Attr
from bsonic.hooks import HookContext
from bsonic.repository import Repository


class Animal(bsonic.Model, collection="unit_hook_animals"):
    name: Attr[str]


class Dog(Animal, entity="dog"):
    pass


class Cat(Animal, entity="cat"):
    pass


class Card(bsonic.Document):
    name: Attr[str]


def nothing(instance: Any, context: HookContext) -> None:
    pass


def other(instance: Any, context: HookContext) -> None:
    pass


def test_the_hooks_of_a_class_are_found_again_after_a_hook_is_added_or_removed() -> None:
    client = bsonic.Client()
    hooks = client._hooks
    assert hooks.points == frozenset()
    assert hooks.matching("after_save", Dog) == ()
    remove = client.hook("after_save", Animal, nothing)
    assert hooks.points == {"after_save"}
    assert [hook.function for hook in hooks.matching("after_save", Dog)] == [nothing]
    assert hooks.matching("after_save", Dog) is hooks.matching("after_save", Dog)  # found once
    client.hook("after_save", None, other)
    assert [hook.function for hook in hooks.matching("after_save", Dog)] == [nothing, other]
    assert [hook.function for hook in hooks.matching("after_save", Card)] == []  # no model: not every model
    remove()
    assert [hook.function for hook in hooks.matching("after_save", Dog)] == [other]
    assert hooks.matching("before_save", Dog) == ()
    assert bsonic.Client()._hooks.matching("after_save", Dog) == ()  # another client's


def test_a_decorator_refuses_a_wrong_point_or_model_before_it_takes_the_function() -> None:
    client = bsonic.Client()
    with pytest.raises(ValueError, match="unknown hook point"):
        client.hook("before_insert")  # type: ignore[call-overload]
    with pytest.raises(TypeError, match="model takes a class"):
        client.hook("after_save", Dog(name="rex"))  # type: ignore[call-overload]
    with pytest.raises(TypeError, match="name takes a non-empty string"):
        client.hook("after_save", None, name=3)  # type: ignore[call-overload]
    assert client._hooks.hooks == ()


def test_a_hook_of_a_mixin_runs_for_the_models_that_inherit_it_and_reaches_the_reads_of_their_bases() -> None:
    class Auditable:
        pass

    class Pet(bsonic.Model, collection="unit_hook_pets"):
        name: Attr[str]

    class Parrot(Pet, Auditable, entity="parrot"):
        pass

    class Badge(bsonic.Document, Auditable):  # an embedded document runs no client hook
        label: Attr[str]

    client = bsonic.Client()
    hooks = client._hooks
    client.hook("after_load", Auditable, nothing)
    client.hook("after_save", Auditable, other)
    assert [hook.function for hook in hooks.matching("after_load", Parrot)] == [nothing]
    assert [hook.function for hook in hooks.matching("after_save", Parrot)] == [other]
    assert hooks.matching("after_save", Pet) == ()
    assert hooks.matching("after_save", Badge) == ()
    assert hooks.reaches("after_load", Parrot)
    assert hooks.reaches("after_load", Pet)  # a repository of Pet reads parrots
    assert not hooks.reaches("after_load", Animal)

    # A subclass created after a read of the base found that hooks did not reach it.
    class Toy(bsonic.Model, collection="unit_hook_toys"):
        name: Attr[str]

    assert not hooks.reaches("after_load", Toy)

    class Robot(Toy, Auditable, entity="robot"):
        pass

    assert hooks.reaches("after_load", Toy)
    assert hooks.reaches("after_load", Robot)


def test_a_hook_refuses_a_class_that_no_model_inherits_or_issubclass_cannot_test() -> None:
    @typing.runtime_checkable
    class Named(typing.Protocol):
        name: str

    class Auditing(typing.Protocol):
        def audit(self) -> None: ...

    @typing.final
    class Final:
        pass

    client = bsonic.Client()
    for target, reason in (
        (list[int], "got list\\[int\\]"),
        (bool, "bool is final"),
        (Final, "Final is final"),
        (Named, "Named cannot be checked with issubclass"),
        (Auditing, "Auditing cannot be checked with issubclass"),
    ):
        with pytest.raises(TypeError, match=f"model takes a class: .*; {reason}"):
            client.hook("after_save", target, nothing)  # type: ignore[call-overload,arg-type]
    assert client._hooks.hooks == ()

    @typing.final
    class Receipt(bsonic.Model, collection="unit_hook_receipts"):
        total: Attr[int]

    client.hook("after_save", Receipt, other)  # a final model is its own target
    assert [hook.function for hook in client._hooks.matching("after_save", Receipt)] == [other]
    client.hook("after_save", object, nothing)  # every model inherits object: as None does
    assert [hook.function for hook in client._hooks.matching("after_save", Dog)] == [nothing]
    assert [hook.function for hook in client._hooks.matching("after_save", Receipt)] == [other, nothing]
    assert client._hooks.matching("after_save", Card) == ()


def test_the_context_is_frozen() -> None:
    client = bsonic.Client()
    context = HookContext("create", Animal, client)
    assert context.session is None
    with pytest.raises(dataclasses.FrozenInstanceError):
        context.operation = "save"  # type: ignore[misc]


def test_hooks_added_and_removed_from_threads_leave_the_registry_whole() -> None:
    client = bsonic.Client()
    hooks = client._hooks
    errors: list[BaseException] = []

    def churn() -> None:
        try:
            for _ in range(300):
                remove = client.hook("after_save", Animal, nothing)
                hooks.matching("after_save", Dog)
                remove()
        except BaseException as error:
            errors.append(error)

    threads = [threading.Thread(target=churn) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert hooks.hooks == ()
    assert hooks.points == frozenset()
    assert hooks.matching("after_save", Dog) == ()


def test_a_hook_reaches_the_reads_of_its_model_its_bases_and_its_subclasses() -> None:
    client = bsonic.Client()
    hooks = client._hooks
    client.hook("after_load", Dog, nothing)
    assert hooks.reaches("after_load", Dog)
    assert hooks.reaches("after_load", Animal)  # a repository of Animal reads dogs
    assert not hooks.reaches("after_load", Cat)
    assert not hooks.reaches("after_save", Dog)
    client.hook("after_load", None, other)
    assert hooks.reaches("after_load", Cat)


def test_a_hook_that_cannot_take_the_instance_and_the_context_is_refused_when_it_is_registered() -> None:
    client = bsonic.Client()

    def model_style(instance: Any) -> None:  # the signature of a model's hook method, without self
        pass

    with pytest.raises(TypeError, match=r"model_style takes \(instance: 'Any'\) -> 'None'.*\(instance, context\)"):
        client.hook("after_save", Animal, model_style)  # type: ignore[call-overload]
    with pytest.raises(TypeError, match="add the context parameter"):
        client.hook("before_delete")(lambda: None)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="add the context parameter"):
        client.hook("after_load", None, lambda instance, context, extra: None)  # type: ignore[call-overload]
    assert client._hooks.hooks == ()

    def with_default(instance: Any, context: HookContext | None = None, *, extra: int = 0) -> None:
        pass

    def variadic(*args: Any) -> None:
        pass

    class Callable:
        def __call__(self, instance: Any, context: HookContext) -> None:
            pass

    client.hook("after_save", Animal, with_default)
    client.hook("after_save", Animal, variadic)
    client.hook("after_save", Animal, Callable(), name="callable")
    client.hook("after_save", Animal, print)  # a builtin whose signature Python may not tell

    def one(instance: Any) -> None:
        pass

    @functools.wraps(one)
    def wrapper(instance: Any, context: HookContext) -> None:  # what is called is the wrapper
        one(instance)

    client.hook("after_save", Animal, wrapper)
    assert len(client._hooks.hooks) == 5


def test_the_model_and_the_hook_may_be_given_by_keyword() -> None:
    client = bsonic.Client()

    @client.hook("after_save", model=Animal)  # dynamoxy's form
    def audit(instance: Any, context: HookContext) -> None:
        pass

    remove = client.hook("after_delete", model=None, hook=nothing)
    assert [(hook.point, hook.model, hook.function) for hook in client._hooks.hooks] == [
        ("after_save", Animal, audit),
        ("after_delete", None, nothing),
    ]
    remove()
    assert len(client._hooks.hooks) == 1


class Audited(bsonic.Model, collection="unit_hook_audited"):
    name: Attr[str]

    @bsonic.after_save
    def evict(self) -> None:
        raise RuntimeError("the cache is down")

    @bsonic.before_delete
    def guard(self) -> None:
        raise PermissionError("kept")


async def test_an_after_hook_that_raises_keeps_no_other_from_running_and_says_the_write_was_applied() -> None:
    ran: list[str] = []
    async with bsonic.testing.memory_client() as client:
        client.hook("after_save", Audited, lambda instance, context: ran.append("audit"), name="audit")

        def outbox(instance: Any, context: HookContext) -> None:
            ran.append("outbox")
            raise ValueError("the outbox is full")

        client.hook("after_save", Audited, outbox)
        audited = client.model(Audited)
        with pytest.raises(RuntimeError, match="the cache is down") as caught:
            await audited.create(Audited(name="a"))
        assert ran == ["audit", "outbox"]  # after the model's hook that raised
        (note,) = caught.value.__notes__
        assert "after_save hook evict of Audited raised after the write was applied (it is not undone)" in note
        assert "1 other(s) raised too: outbox (ValueError: the outbox is full)" in note
        assert await audited.find().count() == 1


async def test_a_before_hook_that_raises_still_stops_the_write_and_the_hooks_after_it() -> None:
    ran: list[str] = []
    async with bsonic.testing.memory_client() as client:
        client.hook("before_delete", Audited, lambda instance, context: ran.append("client"), name="client")
        audited = client.model(Audited)
        with pytest.raises(RuntimeError):
            await audited.create(Audited(name="a"))
        (stored,) = await audited.find().all()
        with pytest.raises(PermissionError, match="kept") as caught:
            await audited.delete(stored)
        assert not getattr(caught.value, "__notes__", None)
        assert ran == []
        assert await audited.find().count() == 1


async def test_the_hooks_of_a_client_keep_no_model_class_alive() -> None:
    async with bsonic.testing.memory_client() as client:
        seen: list[str] = []
        client.hook("after_save", None, lambda instance, context: seen.append(type(instance).__name__), name="seen")
        client.hook("after_load", None, nothing)

        async def write_and_read() -> weakref.ref[type]:
            class Plugin(bsonic.Model, collection="unit_hook_plugins"):  # a class of a test, or a plugin's
                name: Attr[str]

            plugins = Repository(client, Plugin)  # client.model() keeps its repositories, and so their models
            plugin = await plugins.create(Plugin(name="made in a function"))
            assert await plugins.get(plugin.id) == plugin
            assert client._hooks.matching("after_save", Plugin)
            assert client._hooks.reaches("after_load", Plugin)
            return weakref.ref(Plugin)

        plugin = await write_and_read()
        assert seen == ["Plugin"]
        gc.collect()
        assert plugin() is None
        # Their entries went with it.
        assert all(key() is not None for _, key in client._hooks._matches)
        assert all(key() is not None for _, key in client._hooks._reaches)
