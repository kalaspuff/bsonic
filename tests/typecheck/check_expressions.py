"""What type checkers infer for paths, conditions, sorts and update actions (``scripts/check_typing.py``)."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, assert_type

import bsonic
from bsonic import Attr, Condition, F, RawPipeline, SortKey, UpdateAction, field
from bsonic.expressions import Path, Size


class Address(bsonic.Document):
    street: Attr[str]
    city: Attr[str] = field(default="Oslo")


class Line(bsonic.Document):
    sku: Attr[str]
    qty: Attr[int] = field(default=1)


class User(bsonic.Model, collection="users"):
    email: Attr[str]
    age: Attr[int | None] = field(default=None)
    score: Attr[float] = field(default=0.0)
    balance: Attr[Decimal] = field(default=Decimal(0))
    session: Attr[timedelta] = field(default=timedelta(0))
    tags: Attr[list[str]] = field(default_factory=list)
    maybe: Attr[list[int] | None] = field(default=None)
    roles: Attr[set[str]] = field(default_factory=set)
    labels: Attr[dict[str, int]] = field(default_factory=dict)
    extra: Attr[dict[str, float] | None] = field(default=None)
    codes: Attr[tuple[str, ...]] = field(default=())
    address: Attr[Address | None] = field(default=None)
    lines: Attr[list[Line]] = field(default_factory=list)
    seen: Attr[datetime | None] = field(default=None)
    joined: Attr[datetime] = field(default_factory=datetime.now)


def conditions(text: str) -> None:
    assert_type(User.age == 3, Condition)
    assert_type(User.age == None, Condition)  # noqa: E711 - the path builds a condition
    assert_type(User.age != 3, Condition)
    assert_type(User.age > 3, Condition)
    assert_type(User.balance >= 10, Condition)
    assert_type(User.balance.between(1, Decimal("2.5")), Condition)
    assert_type(User.score < 1, Condition)
    assert_type(User.email.is_in(["a", None]), Condition)
    assert_type(User.email.not_in(["a"]), Condition)
    assert_type(User.age.exists() & User.email.not_exists(), Condition)
    assert_type((User.age > 1) | ~(User.age < 9), Condition)
    assert_type(bsonic.and_(User.age > 1, User.email == "a"), Condition)
    assert_type(bsonic.or_(User.age > 1), Condition)
    assert_type(bsonic.or_(), Condition)  # matches no document
    assert_type(bsonic.not_(User.age > 1), Condition)
    assert_type(bsonic.raw_filter({"a": 1}) & (User.age > 1), Condition)
    assert_type(User.email.starts_with(text), Condition)
    assert_type(User.email.ends_with(text, ignore_case=True), Condition)
    assert_type(User.email.contains_text(text), Condition)
    assert_type(User.email.regex("^a+"), Condition)
    # Patterns are literals: pyright and pyrefly refuse others (mypy does not check LiteralString).
    User.email.regex(text)  # pyright: ignore[reportArgumentType]
    User.age.starts_with("1")  # type: ignore[misc]
    _ = User.age > "3"  # type: ignore[operator]
    _ = User.age.between("1", "2")  # type: ignore[arg-type]
    User.email.is_in([1])  # type: ignore[list-item]


def arrays() -> None:
    assert_type(User.tags.contains("a"), Condition)
    assert_type(User.roles.contains("a"), Condition)
    assert_type(User.maybe.contains(1), Condition)
    assert_type(User.tags.contains_all(["a"]), Condition)
    assert_type(User.tags.contains_any(["a"]), Condition)
    assert_type(User.tags.size(), Size)
    assert_type(User.tags.size() > 2, Condition)
    assert_type(User.tags.size().between(1, 2), Condition)
    assert_type(User.tags.elem_match(lambda tag: (tag >= "a") & (tag < "b")), Condition)
    assert_type(User.lines.elem_match(Line.sku == "x", Line.qty >= 2), Condition)
    assert_type(User.lines.elem_match(lambda line: line.sku == "x"), Condition)
    User.tags.contains(1)  # type: ignore[arg-type]
    User.email.contains("a")  # type: ignore[misc, arg-type]
    User.email.size()  # type: ignore[misc]
    User.tags.elem_match(lambda tag: tag > 1)  # type: ignore[operator]


def paths() -> None:
    assert_type(User.address.city, Path[Any])
    assert_type(User.address.city == "Oslo", Condition)
    assert_type(User.tags[0], Path[str])
    assert_type(User.maybe[0], Path[int])
    assert_type(User.labels["de"], Path[int])
    assert_type(User.extra["de"], Path[float])
    assert_type(User.codes[0], Path[str])
    assert_type(User.address["city"], Path[Any])
    assert_type(User.lines[0], Path[Line])
    assert_type(User.lines.each(), Path[Line])
    assert_type(User.tags.where(lambda tag: tag == "a"), Path[str])
    assert_type(User.lines.where(Line.sku == "x"), Path[Line])
    assert_type(F("legacy.code"), Path[Any])
    assert_type(bsonic.path(User, "age", allow=(User.age, User.email)), Path[Any])
    assert_type(User.age.desc(), SortKey)
    assert_type(User.age.asc(), SortKey)
    _ = "a" in User.tags  # type: ignore[misc]
    User.tags.each(1)  # type: ignore[call-arg]
    User.roles.each()  # type: ignore[misc]


def free(name: str) -> None:
    F(name)  # pyright: ignore[reportArgumentType]


def updates() -> None:
    assert_type(User.email.set("a"), UpdateAction)
    assert_type(User.balance.set(3), UpdateAction)
    assert_type(User.age.set(None), UpdateAction)
    assert_type(User.age.remove(), UpdateAction)
    assert_type(User.age.increment(), UpdateAction)
    assert_type(User.age.decrement(2), UpdateAction)
    assert_type(User.score.increment(0.5), UpdateAction)
    assert_type(User.balance.increment(Decimal("0.5")), UpdateAction)
    assert_type(User.session.increment(timedelta(seconds=1)), UpdateAction)
    assert_type(User.score.mul(2), UpdateAction)
    assert_type(User.age.min(3), UpdateAction)
    assert_type(User.score.max(3.0), UpdateAction)
    assert_type(User.score.add(1.5), UpdateAction)
    assert_type(User.roles.add({"a"}), UpdateAction)
    assert_type(User.tags.add_to_set(["a", "b"]), UpdateAction)
    assert_type(User.seen.set_now(), UpdateAction)
    assert_type(User.joined.set_now(), UpdateAction)
    assert_type(User.age.rename_to("years"), UpdateAction)
    assert_type(User.age.rename_from("years"), UpdateAction)
    assert_type(User.roles.discard({"a"}), UpdateAction)
    assert_type(User.tags.append(["a"]), UpdateAction)
    assert_type(User.tags.prepend(["a"]), UpdateAction)
    assert_type(User.tags.push("a", "b", slice=-10, sort=1), UpdateAction)
    assert_type(User.lines.push(Line(sku="x"), sort=Line.qty.desc()), UpdateAction)
    assert_type(User.tags.pull("a"), UpdateAction)
    assert_type(User.lines.pull(Line.qty == 0), UpdateAction)
    assert_type(User.tags.pull(lambda tag: tag.starts_with("x")), UpdateAction)
    assert_type(User.tags.pop_first(), UpdateAction)
    assert_type(User.tags.pop_last(), UpdateAction)
    assert_type(User.email.set_on_insert("a"), UpdateAction)
    assert_type(User.lines.each().qty.increment(), UpdateAction)
    assert_type(User.lines.where(Line.sku == "x").qty.set(0), UpdateAction)
    assert_type(bsonic.raw_update({"$currentDate": {"seen": True}}), UpdateAction)
    assert_type(bsonic.raw_pipeline([{"$match": {}}]), RawPipeline)
    User.email.set(1)  # type: ignore[arg-type]
    User.email.increment()  # type: ignore[misc]
    User.session.increment()  # type: ignore[call-arg]
    User.tags.append([1])  # type: ignore[list-item]
    User.roles.append(["a"])  # type: ignore[misc, arg-type]
    User.tags.discard(["a"])  # type: ignore[misc, arg-type]
    User.tags.add_to_set([1])  # type: ignore[list-item]
    User.roles.add_to_set(["a"])  # type: ignore[misc, arg-type]
    User.age.add_to_set([1])  # type: ignore[misc, arg-type]
    User.age.rename_to(1)  # type: ignore[arg-type]
    User.age.set_now()  # type: ignore[misc]
    User.email.set_now()  # type: ignore[misc]
    User.email.pop_first()  # type: ignore[misc]
