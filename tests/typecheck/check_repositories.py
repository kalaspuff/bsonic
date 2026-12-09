"""What type checkers infer for repositories, queries and models' persistence methods (``scripts/check_typing.py``)."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal, Self, assert_type, overload, override

import bsonic
from bsonic import Attr, Condition, Page, Query, QueryCursor, Repository, UpdateResult, field
from bsonic.query import ProjectedQuery


class User(bsonic.Model, collection="users"):
    email: Attr[str]
    name: Attr[str] = field(default="")
    age: Attr[int | None] = field(default=None)
    visits: Attr[int] = field(default=0)
    score: Attr[float] = field(default=0.0)
    balance: Attr[Decimal] = field(default=Decimal(0))
    online: Attr[timedelta] = field(default=timedelta(0))
    tags: Attr[list[str]] = field(default_factory=list)
    roles: Attr[set[str]] = field(default_factory=set)
    created_at: Attr[datetime] = bsonic.created_at()
    version: Attr[str] = bsonic.version()


class Note(bsonic.Model, collection="notes"):
    title: Attr[str]


class Address(bsonic.Document):
    city: Attr[str]


class Ticket(bsonic.Model, collection="tickets"):
    id: Attr[str] = bsonic.id_field()
    labels: Attr[list[str] | None] = field(default=None)
    sizes: Attr[tuple[int, ...]] = field(default=())
    address: Attr[Address | None] = field(default=None)
    addresses: Attr[list[Address]] = field(default_factory=list)


class Card(bsonic.Document):
    name: Attr[str]
    age: Attr[int | None] = field(default=None)


class SoftRepository(Repository["Soft"]):
    """Written before its model, which it names as a string."""

    def live(self) -> Query[Soft]:
        return self.find(Soft.deleted == False)  # noqa: E712


class Soft(bsonic.Model, collection="soft", repository=SoftRepository):
    name: Attr[str]
    deleted: Attr[bool] = field(default=False)


class AnyRepository[M: bsonic.Model](Repository[M]):
    pass


class Shared(bsonic.Model, abstract=True, repository=AnyRepository):
    name: Attr[str]


class UserRepository(Repository[User]):
    async def by_email(self, email: str) -> User | None:
        return await self.find(User.email == email).first()


async def repositories(client: bsonic.Client, user_id: bsonic.ObjectId) -> None:
    users = client.model(User)
    assert_type(users, Repository[User])
    assert_type(users.model_class, type[User])
    assert_type(users.collection, bsonic.Collection)
    assert_type(await users.get(user_id), User | None)
    assert_type(await users.get_or_raise(user_id), User)
    assert_type(await users.exists(user_id), bool)
    assert_type(await users.batch_get([user_id]), list[User])
    assert_type(await users.estimated_count(), int)
    user = await users.get_or_raise(user_id)
    assert_type(await users.refresh(user), User)
    assert_type(await users.create(User(email="a@example.com")), User)
    assert_type(await users.put(user), User)
    assert_type(await users.save(user, condition=User.age >= 18), User)
    assert_type(await users.update(user, User.visits.increment()), User)
    assert_type(await users.update(user_id, User.name.set("A"), upsert=True), User)
    assert_type(await users.update(user_id, User.name.set("A"), returning=False), None)
    assert_type(await users.update(user, bsonic.raw_pipeline([{"$set": {"a": 1}}])), User)
    assert_type(await user.update(User.visits.increment()), User)
    assert_type(await user.update(User.visits.increment(), returning=False), None)
    assert_type(await users.delete(user), User | None)
    assert_type(await users.delete(user_id, condition=User.age == 1), User | None)
    assert_type(await users.delete(user, returning=False), bool)
    assert_type(await users.delete(user_id, condition=User.age == 1, returning=False), bool)
    assert_type(await users.delete(user_id, returning=True), User | None)
    assert_type(await users.find_one_and_update(User.age == 1, User.name.set("A"), sort=User.name), User | None)
    assert_type(await users.find_one_and_delete(User.age == 1, sort=[User.name, User.age.desc()]), User | None)
    assert_type(await users.update_many(User.age == 1, User.visits.increment()), UpdateResult)
    assert_type(await users.update_many(User.age == 1, User.visits.increment(), upsert=True), UpdateResult)
    assert_type(await users.delete_many(User.age == 1), int)
    assert_type(await users.find(User.age == 1).update(User.visits.increment()), UpdateResult)
    assert_type(await users.find(User.age == 1).delete(), int)
    assert_type(users.with_options(read_preference="nearest"), Repository[User])
    assert_type(users.without_hooks(), Repository[User])
    assert_type(users.without_hooks("send_welcome", "audit"), Repository[User])
    assert_type(await UserRepository(client).without_hooks().by_email("a@example.com"), User | None)
    users.without_hooks(1)  # type: ignore[arg-type]
    # Type checkers cannot tell which repository class a class keyword names: the model's own
    # repository is seen as the plain one, and its methods are reached through a repository made as such.
    assert_type(client.model(Soft), Repository[Soft])
    assert_type(SoftRepository(client, Soft).live(), Query[Soft])
    assert_type(await Soft.find(client).first(), Soft | None)
    assert_type(await UserRepository(client).by_email("a@example.com"), User | None)
    await users.create(Note(title="a"))  # type: ignore[arg-type]
    await users.save(Note(title="a"))  # type: ignore[arg-type]
    client.model(bsonic.Document)  # type: ignore[type-var]


async def queries(client: bsonic.Client) -> None:
    query = client.model(User).find(User.age >= 18)
    assert_type(query, Query[User])
    built = query.filter(User.name == "a").sort(User.name, User.age.desc()).limit(5).skip(1).batch_size(10)
    assert_type(built.prefetch(2).hint("age_1").comment("why").timeout(2.5).page_size(20).after(None), Query[User])
    assert_type(built.collation({"locale": "en", "strength": 2}).allow_disk_use().allow_disk_use(False), Query[User])
    assert_type(built.read_preference("secondaryPreferred"), Query[User])
    assert_type(built.read_preference(bsonic.ReadPreference.nearest(tags=[{"region": "eu"}])), Query[User])
    assert_type(await built.explain(), bsonic.QueryPlan)
    assert_type(await built.explain("executionStats"), bsonic.ExecutionPlan)
    assert_type((await built.explain("allPlansExecution"))["executionStats"], dict[str, Any])
    assert_type((await built.explain())["queryPlanner"], dict[str, Any])
    assert_type(await built.raw().explain("allPlansExecution"), bsonic.ExecutionPlan)
    assert_type(await built.raw().explain(), bsonic.QueryPlan)
    built.collation("en")  # type: ignore[arg-type]
    built.allow_disk_use("yes")  # type: ignore[arg-type]
    built.read_preference("nowhere")  # type: ignore[arg-type]
    await built.explain("everything")  # type: ignore[call-overload]
    verbosity: bsonic.ExplainVerbosity = "queryPlanner"
    assert_type(await client.model(User).collection.explain({"age": 1}, verbosity=verbosity), bsonic.QueryPlan)
    assert_type(await built.explain(verbosity), bsonic.QueryPlan)
    collection = client.model(User).collection
    assert_type(await collection.explain({"age": 1}, verbosity="executionStats"), bsonic.ExecutionPlan)
    assert_type(built.on_decode_error("skip").on_decode_error(lambda error: None), Query[User])
    assert_type(await query.first(), User | None)
    assert_type(await query.one(), User)
    assert_type(await query.all(), list[User])
    assert_type(await query.count(), int)
    assert_type(await query.exists(), bool)
    page = await query.page()
    assert_type(page, Page[User])
    assert_type(page.items, list[User])
    assert_type(page.cursor, str | None)
    assert_type(page.has_more, bool)
    async for each in query.pages():
        assert_type(each, Page[User])
    assert_type(query.pages(), AsyncGenerator[Page[User]])
    async for user in query:
        assert_type(user, User)
    async with query.cursor() as cursor:
        assert_type(cursor, QueryCursor[User])
        async for user in cursor:
            assert_type(user, User)
    assert_type(query.limit(0), Query[User])
    assert_type(await query.distinct(User.name), list[str])
    assert_type(await query.distinct(User.age), list[int | None])
    assert_type(await query.distinct(User.tags), list[str])
    assert_type(await query.distinct(User.roles), list[str])
    assert_type(await query.distinct(User.balance), list[Decimal])
    assert_type(await query.ids(), list[Any])
    tickets = client.model(Ticket).find()
    assert_type(await tickets.distinct(Ticket.labels), list[str | None])
    assert_type(await tickets.distinct(Ticket.sizes), list[int])
    assert_type(await tickets.distinct(Ticket.addresses), list[Address])
    assert_type(await tickets.ids(), list[Any])  # `id` may be an ordinary field: the id's path types them
    assert_type(await tickets.ids(Ticket.id), list[str])
    await tickets.ids(Ticket.labels)  # (refused at runtime: not the id)
    await tickets.ids("id")  # type: ignore[call-overload]
    # Partial and shaped reads (docs/design/api.md 5.5).
    assert_type(query.only(User.name, User.age), Query[User])
    assert_type(query.exclude(User.tags).read_only(), Query[User])
    projected = query.project(Card)
    assert_type(projected, ProjectedQuery[Card])
    assert_type(await projected.all(), list[Card])
    assert_type(await projected.first(), Card | None)
    assert_type(await projected.one(), Card)
    assert_type(await projected.page(), Page[Card])
    async for card_page in projected.pages():
        assert_type(card_page, Page[Card])
    async for card in projected:
        assert_type(card, Card)
    async with projected.cursor() as cards:
        assert_type(cards, QueryCursor[Card])
    raw = query.only(User.name).raw()
    assert_type(raw, ProjectedQuery[bsonic.RawDocument])
    document = await raw.one()
    assert_type(document["name"], Any)
    assert_type(document.get("name"), Any | None)
    assert_type(len(document), int)
    assert_type(bytes(document), bytes)
    query.only("name")  # type: ignore[arg-type]
    query.exclude(User.name, 3)  # type: ignore[arg-type]
    query.project(Card).sort(User.name)  # type: ignore[attr-defined]
    await query.distinct("name")  # type: ignore[call-overload]
    query.limit("5")  # type: ignore[arg-type]
    query.on_decode_error("ignore")  # type: ignore[arg-type]
    query.sort("name")  # type: ignore[arg-type]


async def models(client: bsonic.Client, user_id: Any) -> None:
    assert_type(await User.get(client, user_id), User | None)
    assert_type(await User.get_or_raise(client, user_id), User)
    await User.delete(client, user_id)  # type: ignore[call-overload]
    assert_type(User.find(client, User.age >= 18), Query[User])
    assert_type(await User.find_one(client, User.age >= 18), User | None)
    assert_type(await User.find_one(client), User | None)
    assert_type(await User.find_one(User.age >= 18, User.name == "a"), User | None)
    assert_type(await client.model(User).find_one(User.age >= 18), User | None)
    await client.model(User).create(email="a@example.com")  # type: ignore[call-arg]
    assert_type(await User.create(client, email="a@example.com", age=3), User)
    assert_type(await User(email="a@example.com").create(client), User)
    await User.create(client, email=3)  # type: ignore[call-overload]
    await User.create(client, unknown=1)  # type: ignore[call-overload]
    user = await User.create(client, email="a@example.com")
    assert_type(user.is_loaded, bool)
    assert_type(await user.save(), User)
    assert_type(await user.update(User.tags.append(["x"])), User)
    assert_type(await user.refresh(), User)
    assert_type(await user.delete(), User | None)
    assert_type(await user.delete(returning=False), bool)
    assert_type(await user.increment(User.visits), User)
    assert_type(await user.increment(User.score, 0.5), User)
    assert_type(await user.decrement(User.balance, Decimal("1.5")), User)
    assert_type(await user.increment(User.online, timedelta(seconds=3)), User)
    assert_type(await user.add(User.roles, "admin"), User)
    assert_type(await user.add(User.roles, {"admin", "owner"}), User)
    assert_type(await user.add(User.tags, "x"), User)
    assert_type(await user.add(User.visits, 2), User)
    await user.delete(bsonic.ObjectId())  # type: ignore[call-overload]
    # A client or a session first: the write runs through it (#321).
    session = client.start_session()
    assert_type(await user.save(session), User)
    assert_type(await user.save(client, condition=User.visits > 0), User)
    assert_type(await user.put(session), User)
    assert_type(await user.put(), User)
    assert_type(await user.update(session, User.tags.append(["x"])), User)
    assert_type(await user.update(client, User.visits.increment(), returning=False), None)
    assert_type(await user.refresh(session), User)
    assert_type(await user.delete(session), User | None)
    assert_type(await user.delete(client, returning=False), bool)
    # None first is no client, so an optional session can be passed along.
    maybe: bsonic.Session | None = None
    assert_type(await user.save(maybe), User)
    assert_type(await user.put(None), User)
    assert_type(await user.update(maybe, User.tags.append(["x"])), User)
    assert_type(await user.update(None, User.visits.increment(), returning=False), None)
    assert_type(await user.refresh(maybe), User)
    assert_type(await user.delete(None), User | None)
    await user.update(User.tags.append(["x"]), session)  # type: ignore[call-overload]
    await user.update(User.tags.append(["x"]), None)  # type: ignore[call-overload]
    await user.save("client")  # type: ignore[arg-type]
    await user.put(user_id, user_id)  # type: ignore[call-arg]
    await user.refresh(3)  # type: ignore[arg-type]
    await user.increment(User.name)  # type: ignore[arg-type]
    await user.add(User.tags, 3)  # type: ignore[arg-type]
    await user.add(User.roles, 3)  # type: ignore[misc]


async def models_without_client(client: bsonic.Client, session: bsonic.Session, user_id: Any) -> None:
    # The client is optional (bsonic.use(), bsonic.set_default_client()): the same calls without
    # it, with the same result types and refusals; a session still goes first where one is passed.
    assert_type(await User.get(user_id), User | None)
    assert_type(await User.get(session, user_id), User | None)
    assert_type(await User.get_or_raise(user_id), User)
    assert_type(await User.get_or_raise(session, user_id), User)
    assert_type(User.find(), Query[User])
    assert_type(User.find(User.age >= 18), Query[User])
    assert_type(User.find(User.age >= 18, User.visits > 3), Query[User])
    assert_type(User.find(session, User.age >= 18), Query[User])
    assert_type(await User.find(User.age >= 18).sort(User.name).first(), User | None)
    assert_type(await User.create(email="a@example.com", age=3), User)
    assert_type(await User.create(session, email="a@example.com"), User)
    assert_type(await User(email="a@example.com").create(), User)
    assert_type(await User(email="a@example.com").create(session), User)
    await User.create(email=3)  # type: ignore[call-overload]
    await User.create(unknown=1)  # type: ignore[call-overload]
    await User.create("a@example.com")  # type: ignore[call-overload]
    await User.create(None, email="a@example.com")  # type: ignore[call-overload]
    await User(email="a@example.com").create(None)  # type: ignore[call-overload]
    await User(email="a@example.com").create("client")  # type: ignore[call-overload]
    await User.get()  # type: ignore[call-overload]
    await User.get("client", user_id)  # type: ignore[call-overload]
    await User.get(client, user_id, user_id)  # type: ignore[call-overload]
    await User.get_or_raise()  # type: ignore[call-overload]
    await User.get_or_raise("client", user_id)  # type: ignore[call-overload]
    User.find(None)  # type: ignore[call-overload]
    User.find("age > 3")  # type: ignore[call-overload]
    User.find(client, client)  # type: ignore[call-overload]
    await User.find_one("age > 3")  # type: ignore[call-overload]
    await User.find_one(client, client)  # type: ignore[call-overload]


# A model's own delete() (a soft delete) overrides the instance method as any method does: with its
# overloads, or passing the arguments on, keeping the client or session that comes first, and adding
# keywords of its own. One signature with the union of the results, or one that drops the client or
# the keywords, is refused by every checker, as for any base method.
class SoftDeleted(bsonic.Model, collection="soft_deleted"):
    deleted_at: Attr[datetime | None] = field(default=None)

    @overload
    async def delete(
        self,
        client: bsonic.Client | bsonic.Session | None = None,
        /,
        *,
        condition: Condition | bool | None = None,
        rules: bool = True,
        atomic: bool = True,
        returning: Literal[True] = True,
        max_cascade: int | None = 10_000,
        soft: bool = True,
    ) -> Self | None: ...
    @overload
    async def delete(
        self,
        client: bsonic.Client | bsonic.Session | None = None,
        /,
        *,
        condition: Condition | bool | None = None,
        rules: bool = True,
        atomic: bool = True,
        returning: Literal[False],
        max_cascade: int | None = 10_000,
        soft: bool = True,
    ) -> bool: ...
    @override
    async def delete(
        self,
        client: bsonic.Client | bsonic.Session | None = None,
        /,
        *,
        condition: Condition | bool | None = None,
        rules: bool = True,
        atomic: bool = True,
        returning: bool = True,
        max_cascade: int | None = 10_000,
        soft: bool = True,
    ) -> Self | bool | None:
        if not soft:
            if returning:
                return await super().delete(client, condition=condition, rules=rules, atomic=atomic)
            return await super().delete(client, condition=condition, rules=rules, returning=False)
        self.deleted_at = datetime.now(UTC)
        await self.save(client, condition=condition)
        return self if returning else True


class Audited(bsonic.Model, collection="audited"):
    @override
    async def delete(self, client: bsonic.Client | bsonic.Session | None = None, /, **options: Any) -> Any:
        return await super().delete(client, **options)


class Touched(bsonic.Model, collection="touched"):
    # save() and refresh() overrides keep the client first too.
    touched: Attr[int] = field(default=0)

    @override
    async def save(
        self, client: bsonic.Client | bsonic.Session | None = None, /, *, condition: Condition | bool | None = None
    ) -> Self:
        self.touched += 1
        return await super().save(client, condition=condition)

    @override
    async def refresh(self, client: bsonic.Client | bsonic.Session | None = None, /) -> Self:
        return await super().refresh(client)


class Dropped(bsonic.Model, collection="dropped"):
    async def delete(self) -> None:  # type: ignore[override]
        await self.save()


class Unaware(bsonic.Model, collection="unaware"):
    # An override written before instance writes took a client: refused, as it drops the positional client.
    async def delete(self, **options: Any) -> Any:  # type: ignore[override]
        return await super().delete(**options)


async def overridden_deletes(soft: SoftDeleted, audited: Audited) -> None:
    assert_type(await soft.delete(), SoftDeleted | None)
    assert_type(await soft.delete(returning=False), bool)
    assert_type(await soft.delete(audited_client(), soft=False), SoftDeleted | None)
    await audited.delete(rules=False)
    await audited.delete(audited_client(), rules=False)


def audited_client() -> bsonic.Client:
    return bsonic.Client("mongodb://localhost")
