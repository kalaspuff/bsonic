"""What type checkers infer for client-level lifecycle hooks: ``Client.hook()`` and ``HookContext``."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, assert_type

import bsonic
from bsonic import Attr, Client, HookContext


class User(bsonic.Model, collection="users"):
    email: Attr[str]


class Admin(User, entity="admin"):
    level: Attr[int]


class Order(bsonic.Model, collection="orders"):
    total: Attr[int]


class Auditable:
    audited_by: str | None = None


class Invoice(bsonic.Model, Auditable, collection="invoices"):
    total: Attr[int]


class Note(bsonic.PydanticModel, collection="notes"):
    text: str


def context(context: HookContext) -> None:
    assert_type(context.operation, bsonic.hooks.HookOperation)
    assert_type(context.model, type)
    assert_type(context.client, Client)
    assert_type(context.session, bsonic.Session | None)
    context.operation = "save"  # type: ignore[misc]


def decorators(client: Client) -> None:
    @client.hook("after_save", User)
    async def audit(user: User, context: HookContext) -> None:
        assert_type(user.email, str)

    @client.hook("before_save", User)
    def normalize(user: User, context: HookContext) -> None:
        user.email = user.email.lower()

    @client.hook("after_load", Note)
    def loaded(note: Note, context: HookContext) -> None:
        assert_type(note.text, str)

    @client.hook("after_delete")  # every model
    def evict(instance: Any, context: HookContext) -> None: ...

    @client.hook("after_save", User, name="audit_admins")
    def admins(user: User, context: HookContext) -> None: ...

    @client.hook("after_save", model=User)  # dynamoxy's form
    def keyword(user: User, context: HookContext) -> None:
        assert_type(user.email, str)

    @client.hook("before_save", Admin)
    def promote(admin: User, context: HookContext) -> None:  # a hook of a base model takes its subclasses
        assert_type(admin, User)

    # A hook of a mixin takes its instances: the models that inherit it.
    @client.hook("before_save", Auditable)
    def stamp(instance: Auditable, context: HookContext) -> None:
        instance.audited_by = "system"

    @client.hook("before_save", Auditable)  # type: ignore[arg-type]
    def not_a_mixin_hook(invoice: Invoice, context: HookContext) -> None: ...

    # The instance is the model's: a hook of another model is refused.
    @client.hook("after_save", User)  # type: ignore[arg-type]
    def wrong_model(order: Order, context: HookContext) -> None: ...

    # A hook takes (instance, context).
    @client.hook("after_save", User)  # type: ignore[arg-type]
    def no_context(user: User) -> None: ...

    @client.hook("after_save", User)  # type: ignore[arg-type]
    def wrong_context(user: User, context: str) -> None: ...

    client.hook("after_saving", User)  # type: ignore[call-overload]


def calls(client: Client) -> None:
    def audit(user: User, context: HookContext) -> None: ...

    def anything(instance: object, context: HookContext) -> None: ...

    remove = client.hook("after_save", User, audit)
    assert_type(remove, Callable[[], None])
    remove()
    assert_type(client.hook("after_delete", None, anything), Callable[[], None])
    assert_type(client.hook("after_load", None, lambda instance, context: None, name="log"), Callable[[], None])
    client.hook("after_save", Order, audit)  # type: ignore[call-overload]

    def stamp(instance: Auditable, context: HookContext) -> None: ...

    assert_type(client.hook("before_save", Auditable, stamp), Callable[[], None])
    client.hook("before_save", Invoice, stamp)  # a hook of the mixin takes the models that inherit it
