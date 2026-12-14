"""Typed paths: the filters, sorts and updates they compile to, and what they refuse (api.md 4 and 6.2)."""

from __future__ import annotations

import enum
import inspect
import re
import timeit
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

import pydantic
import pytest

import bsonic
from bsonic import Attr, F, InvalidDocumentError, ObjectId, ValidationError, expr, field
from bsonic.expressions import SortKey, compile_filter, compile_sort, compile_update


class Color(enum.StrEnum):
    RED = "red"
    BLUE = "blue"


class Address(bsonic.Document):
    street: Attr[str]
    city: Attr[str] = field(default="Oslo")
    size: Attr[int] = field(default=0)  # named like a method of paths


class Line(bsonic.Document):
    sku: Attr[str]
    qty: Attr[int] = field(default=1, ge=0)
    parts: Attr[list[int]] = field(default_factory=list)


class Card(bsonic.Document):
    kind: Attr[Literal["card"]] = field(default="card")
    last4: Attr[str] = field(default="0000")


class Invoice(bsonic.Document):
    kind: Attr[Literal["invoice"]] = field(default="invoice")
    number: Attr[int] = field(default=0)


class User(bsonic.Model, collection="users"):
    email: Attr[str] = field(unique=True)
    name: Attr[str] = field(default="", stored_name="n")
    age: Attr[int | None] = field(default=None, ge=0, le=150)
    score: Attr[float] = field(default=0.0)
    balance: Attr[Decimal] = field(default=Decimal(0), ge=0)
    born: Attr[date | None] = field(default=None)
    seen: Attr[datetime | None] = field(default=None)
    session: Attr[timedelta] = field(default=timedelta(minutes=5), le=timedelta(hours=1))
    key: Attr[uuid.UUID | None] = field(default=None)
    color: Attr[Color] = field(default=Color.RED)
    tags: Attr[list[str]] = field(default_factory=list, max_length=5)
    roles: Attr[set[str]] = field(default_factory=set)
    scores: Attr[list[int]] = field(default_factory=list, min_length=1)
    address: Attr[Address | None] = field(default=None)
    lines: Attr[list[Line]] = field(default_factory=list)
    labels: Attr[dict[str, int]] = field(default_factory=dict)
    payment: Attr[Card | Invoice | None] = field(default=None, discriminator="kind")
    meta: Attr[Any] = field(default=None)
    secret_hash: Attr[str] = field(default="", secret=True)
    created: Attr[datetime | None] = bsonic.created_at()
    updated: Attr[datetime | None] = bsonic.updated_at()
    revision: Attr[str | None] = bsonic.version()


class Place(bsonic.Model, collection="places"):
    opened: Attr[datetime | None] = field(default=None)
    closes: Attr[datetime | None] = field(default=None, ge=datetime(2000, 1, 1, tzinfo=UTC))


class Post(bsonic.Model, collection="posts"):
    title: Attr[str]


class Basket(bsonic.Document):
    lines: Attr[list[Line]] = field(default_factory=list, max_length=3, min_length=1)


class Shop(bsonic.Model, collection="shops"):
    basket: Attr[Basket | None] = field(default=None)
    baskets: Attr[list[Basket]] = field(default_factory=list)


class Grid(bsonic.Model, collection="grids"):
    rows: Attr[list[list[int] | None]] = field(default_factory=list)


class Article(bsonic.PydanticModel, collection="articles"):
    name: str = ""
    age: int = 0
    labels: list[str] = pydantic.Field(default_factory=list)


def where(condition: bsonic.Condition) -> dict[str, Any]:
    return condition.to_filter()


def updated(*actions: bsonic.UpdateAction) -> dict[str, Any]:
    compiled = compile_update(actions, User)
    assert isinstance(compiled.update, dict)
    return {key: {path: plain(value) for path, value in fields.items()} for key, fields in compiled.update.items()}


def plain(value: Any) -> Any:
    from bsonic.expressions import _plain

    return _plain(value)


def guards(*actions: bsonic.UpdateAction) -> list[tuple[dict[str, Any], str, str]]:
    return [(condition.to_filter(), error.path, error.message) for condition, error in compile_update(actions).guards]


# ---- comparisons -----------------------------------------------------------------------------


def test_comparisons_use_explicit_operators() -> None:
    assert where(User.age == 3) == {"age": {"$eq": 3}}
    assert where(User.age != 3) == {"age": {"$ne": 3}}
    assert where(User.age > 3) == {"age": {"$gt": 3}}
    assert where(User.age >= 3) == {"age": {"$gte": 3}}
    assert where(User.age < 3) == {"age": {"$lt": 3}}
    assert where(User.age <= 3) == {"age": {"$lte": 3}}
    assert where(User.age.between(18, 65)) == {"age": {"$gte": 18, "$lte": 65}}
    assert where(User.name == "Ada") == {"n": {"$eq": "Ada"}}  # the stored name
    assert where(User.id == ObjectId("65f0a1b2c3d4e5f6a7b8c9d0")) == {
        "_id": {"$eq": ObjectId("65f0a1b2c3d4e5f6a7b8c9d0")}
    }


def test_none_matches_null_and_missing() -> None:
    assert where(User.age == None) == {"age": {"$eq": None}}  # noqa: E711 - the path builds a condition
    assert where(User.age != None) == {"age": {"$ne": None}}  # noqa: E711
    assert where(User.email == None) == {"email": {"$eq": None}}  # noqa: E711 - any field may be missing
    with pytest.raises(TypeError, match="compare with None by == None"):
        _ = User.age > None  # type: ignore[operator]


def test_values_are_checked_by_the_field_and_never_become_operators() -> None:
    with pytest.raises(ValidationError, match=r"^User\.email: expected str, got dict$") as caught:
        _ = User.email == {"$ne": None}  # type: ignore[comparison-overlap]
    assert [(error.path, error.message) for error in caught.value.errors] == [("email", "expected str, got dict")]
    with pytest.raises(ValidationError, match="expected int"):
        _ = User.age > "3"  # type: ignore[operator]
    with pytest.raises(InvalidDocumentError, match="keys must not start with '\\$'"):
        _ = User.meta == {"$gt": 1}
    with pytest.raises(InvalidDocumentError, match="keys must not contain '\\.'"):
        _ = User.meta == {"a": [{"b.c": 1}]}
    assert where(User.meta == {"a": 1}) == {"meta": {"$eq": {"a": 1}}}


def test_regular_expressions_are_not_values() -> None:
    with pytest.raises(ValidationError, match="a regular expression is not a value"):
        _ = User.meta == re.compile("^a")
    with pytest.raises(ValidationError, match="a regular expression is not a value"):
        _ = F("legacy") == bsonic.Regex("^a", "")
    with pytest.raises(ValidationError, match="a regular expression is not a value"):
        F("legacy").is_in([re.compile("x")])
    with pytest.raises(ValidationError, match="expected str"):
        _ = User.email == re.compile("^a")  # type: ignore[comparison-overlap]


def test_values_are_stored_as_the_field_stores_them() -> None:
    assert where(User.born == date(1990, 1, 2)) == {"born": {"$eq": datetime(1990, 1, 2, tzinfo=UTC)}}
    assert where(User.session > timedelta(seconds=1.5)) == {"session": {"$gt": 1500}}
    assert where(User.color == Color.BLUE) == {"color": {"$eq": "blue"}}
    assert where(User.color == "blue") == {"color": {"$eq": "blue"}}  # type: ignore[comparison-overlap]
    assert where(User.balance >= 10) == {"balance": {"$gte": Decimal(10)}}
    assert where(User.score > 1) == {"score": {"$gt": 1.0}}
    key = uuid.uuid4()
    assert where(User.key == key) == {"key": {"$eq": key}}
    text = "65f0a1b2c3d4e5f6a7b8c9d0"
    assert where(User.id == text) == {"_id": {"$eq": ObjectId(text)}}
    stamp = datetime(2024, 5, 6, 7, 8, 9, 123456, tzinfo=UTC)
    assert where(User.seen < stamp) == {"seen": {"$lt": datetime(2024, 5, 6, 7, 8, 9, 123000, tzinfo=UTC)}}


def test_sets_compare_in_any_order() -> None:
    assert where(User.roles == {"b", "a"}) == where(User.roles == {"a", "b"})
    assert where(User.roles == {"b", "a"})["roles"]["$size"] == 2
    assert sorted(where(User.roles == {"b", "a"})["roles"]["$all"]) == ["a", "b"]
    assert where(User.roles == set()) == {"roles": {"$size": 0}}
    assert where(User.roles != {"a"}) == {"roles": {"$not": {"$size": 1, "$all": ["a"]}}}
    with pytest.raises(TypeError, match="a set's stored order is not its own"):
        User.roles.is_in([{"a"}])


def test_membership() -> None:
    assert where(User.age.is_in([1, 2, None])) == {"age": {"$in": [1, 2, None]}}
    assert where(User.age.not_in([1])) == {"age": {"$nin": [1]}}
    assert where(User.age.is_in([])) == {"age": {"$in": []}}
    with pytest.raises(ValidationError, match=r"User\.age: expected int"):
        User.age.is_in([1, "2"])  # type: ignore[list-item]
    with pytest.raises(TypeError, match="takes an iterable of values, got str"):
        User.email.is_in("abc")
    assert where(User.age.exists()) == {"age": {"$exists": True}}
    assert where(User.age.not_exists()) == {"age": {"$exists": False}}


def unordered(first: int, second: int) -> tuple[set[int], set[int]]:
    """Two sets of the same ints that iterate in different orders (the one added first takes the slot)."""
    one, two = {first}, {second}
    one.add(second)
    two.add(first)
    assert one == two
    assert list(one) != list(two)
    return one, two


def test_conditions_of_a_set_of_values_are_the_same_in_every_process() -> None:
    # A set's order is its hashes' (of strings, different in each process): a view's pipeline and an
    # index's partial filter must be the same wherever they are declared, so a set's values are sorted.
    one, two = unordered(1, 9)
    conditions = (
        lambda values: User.age.is_in(values),
        lambda values: User.age.not_in(values),
        lambda values: User.scores.contains_any(values),
        lambda values: User.scores.contains_all(values),
    )
    for condition in conditions:
        assert where(condition(one)) == where(condition(two))
        assert where(condition(frozenset(one))) == where(condition(two))
    assert where(User.age.is_in(one | {None})) == where(User.age.is_in(two | {None}))  # by their BSON
    # Values that Python orders sort as they compare, without encoding them again.
    assert where(User.age.is_in(two)) == {"age": {"$in": [1, 9]}}
    # A list keeps its order, as given.
    assert where(User.age.is_in([9, 1])) == {"age": {"$in": [9, 1]}}
    # Values that compare unordered (NaN) or that refuse to compare (a Decimal NaN raises
    # InvalidOperation) sort by their BSON.
    nan = float("nan")
    floats = [repr(where(User.score.is_in(values))) for values in ({nan, 1.0, 0.5}, {0.5, 1.0, nan}, {1.0, nan, 0.5})]
    assert floats[0] == floats[1] == floats[2]
    nans = ({Decimal("NaN"), Decimal(1)}, {Decimal(1), Decimal("NaN")})
    decimals = [repr(where(User.meta.is_in(values))) for values in nans]
    assert decimals[0] == decimals[1]
    assert where(User.scores.contains_any((9, 1))) == {"scores": {"$in": [9, 1]}}


# ---- arrays ----------------------------------------------------------------------------------


def test_array_conditions() -> None:
    assert where(User.tags.contains("admin")) == {"tags": {"$eq": "admin"}}
    assert where(User.tags.contains_all(["a", "b"])) == {"tags": {"$all": ["a", "b"]}}
    assert where(User.tags.contains_any(["a", "b"])) == {"tags": {"$in": ["a", "b"]}}
    assert where(User.roles.contains("x")) == {"roles": {"$eq": "x"}}
    with pytest.raises(ValidationError, match=r"User\.tags\[\*\]: expected str, got int"):
        User.tags.contains(1)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="is for lists and sets"):
        User.email.contains("a")  # type: ignore[misc]
    with pytest.raises(ValueError, match="needs at least one value"):
        User.tags.contains_all([])


def test_sizes() -> None:
    assert where(User.tags.size() == 2) == {"tags": {"$size": 2}}
    assert where(User.tags.size() != 2) == {"tags": {"$not": {"$size": 2}}}
    assert where(User.tags.size() > 2) == {"tags.2": {"$exists": True}}
    assert where(User.tags.size() >= 2) == {"tags.1": {"$exists": True}}
    assert where(User.tags.size() >= 0) == {"tags": {"$type": "array"}}
    assert where(User.tags.size() < 2) == {"tags": {"$type": "array"}, "tags.1": {"$exists": False}}
    assert where(User.tags.size() <= 2) == {"tags": {"$type": "array"}, "tags.2": {"$exists": False}}
    assert where(User.tags.size().between(1, 3)) == {
        "$and": [{"tags.0": {"$exists": True}}, {"tags": {"$type": "array"}, "tags.3": {"$exists": False}}]
    }
    assert where(~(User.tags.size() <= 2)) == {"$nor": [{"tags": {"$type": "array"}, "tags.2": {"$exists": False}}]}
    assert where(User.tags.size() <= 0) == {"tags": {"$size": 0}}
    assert where(User.tags.size() < 1) == {"tags": {"$size": 0}}
    assert where(User.lines.parts.size() > 3) == {"lines.parts.3": {"$exists": True}}  # any line's parts


def test_sizes_of_arrays_of_documents() -> None:
    # MongoDB reads lines.2 as an index or as a key "2" of the elements: 0 and 1 have exact
    # filters, other bounds count with $expr, which reads fields at the top of a filter only.
    non_empty = {"$type": "array", "$not": {"$size": 0}}
    assert where(User.lines.size() > 0) == {"lines": non_empty}
    assert where(User.lines.size() >= 1) == {"lines": non_empty}
    assert where(~(User.lines.size() > 0)) == {"lines": {"$not": non_empty}}
    assert where(User.lines.size() < 1) == {"lines": {"$size": 0}}
    assert where(User.lines.size() >= 0) == {"lines": {"$type": "array"}}
    assert where(User.lines.size() == 3) == {"lines": {"$size": 3}}
    assert where(User.meta.size() > 0) == {"meta": non_empty}
    assert where(F("legacy").size() > 0) == {"legacy": non_empty}
    assert where(User.lines.size() > 2) == {
        "$expr": {"$and": [{"$isArray": "$lines"}, {"$gte": [{"$size": "$lines"}, {"$literal": 3}]}]}
    }
    assert where(~(User.lines.size() <= 2)) == {
        "$nor": [{"$expr": {"$and": [{"$isArray": "$lines"}, {"$lte": [{"$size": "$lines"}, {"$literal": 2}]}]}}]
    }
    assert where(Shop.basket.lines.size() < 3) == {
        "$expr": {"$and": [{"$isArray": "$basket.lines"}, {"$lte": [{"$size": "$basket.lines"}, {"$literal": 2}]}]}
    }
    assert where(Shop.baskets.elem_match(Basket.lines.size() > 0)) == {"baskets": {"$elemMatch": {"lines": non_empty}}}
    with pytest.raises(TypeError, match=r"Basket\.lines\.size\(\) > 1: the elements of Basket\.lines may be documents"):
        Shop.baskets.elem_match(Basket.lines.size() > 1)
    with pytest.raises(TypeError, match="only a field at the top of a filter can be counted"):
        _ = Shop.baskets[0].lines.size() > 1
    with pytest.raises(TypeError, match=r"may go through an array.*compare in elem_match\(\) of the outer array"):
        _ = Shop.baskets.lines.size() > 0
    with pytest.raises(TypeError, match="may go through an array"):
        _ = F("legacy.codes").size() > 0
    with pytest.raises(TypeError, match="may go through an array"):
        _ = User.meta["codes"].size() > 0
    with pytest.raises(TypeError, match=r"\$expr counts the elements of a field at the top of a filter only"):
        User.lines.elem_match(F("codes").size() > 2).to_filter()


def test_sizes_of_nested_arrays() -> None:
    # Inside elem_match(), the form of fields considers only the elements that are arrays or
    # documents, so an upper bound needs no $type, which could not stand beside it.
    assert where(Grid.rows.elem_match(lambda row: row.size() <= 1)) == {
        "rows": {"$elemMatch": {"1": {"$exists": False}}}
    }
    assert where(Grid.rows.elem_match(lambda row: row.size() < 1)) == {"rows": {"$elemMatch": {"$size": 0}}}
    assert where(Grid.rows.elem_match(lambda row: row.size().between(1, 2))) == {
        "rows": {"$elemMatch": {"0": {"$exists": True}, "2": {"$exists": False}}}
    }
    assert where(Grid.rows.elem_match(lambda row: ~(row.size() <= 1))) == {
        "rows": {"$elemMatch": {"1": {"$not": {"$exists": False}}}}
    }
    assert where(User.lines.elem_match(Line.parts.size() <= 1)) == {
        "lines": {"$elemMatch": {"parts": {"$type": "array"}, "parts.1": {"$exists": False}}}
    }
    compiled = compile_update([Grid.rows.where(lambda row: row.size() < 2).set([])], Grid)
    assert plain(compiled.array_filters) == [{"l0": {"$type": "array"}, "l0.1": {"$exists": False}}]


def test_pull_of_arrays_compares_whole_elements() -> None:
    def pulled(action: bsonic.UpdateAction) -> dict[str, Any]:
        update = compile_update([action], Grid).update
        assert isinstance(update, dict)
        return plain(update)

    assert pulled(Grid.rows.pull(lambda row: row.size() == 0)) == {"$pull": {"rows": {"$size": 0}}}
    assert pulled(Grid.rows.pull(lambda row: row.contains(5))) == {"$pull": {"rows": {"$eq": 5}}}
    assert pulled(Grid.rows.pull([5, 6])) == {"$pull": {"rows": {"$eq": [5, 6]}}}
    # $pull tests fields and indexes of document elements only: these would never match.
    message = r"Grid\.rows\.pull\(\): MongoDB tests indexes of elements that are documents only"
    with pytest.raises(TypeError, match=message):
        Grid.rows.pull(lambda row: row.size() > 1)
    with pytest.raises(TypeError, match=message):
        Grid.rows.pull(lambda row: row.size() <= 1)
    with pytest.raises(TypeError, match=message):
        Grid.rows.pull(lambda row: row[0] == 5)


def test_guards_count_arrays_of_documents_with_expr() -> None:
    assert guards(Shop.basket.lines.append([Line(sku="x")])) == [
        (
            {
                "$and": [
                    {"basket": {"$type": "object"}},
                    {
                        "$nor": [
                            {
                                "$expr": {
                                    "$and": [
                                        {"$isArray": "$basket.lines"},
                                        {"$gte": [{"$size": "$basket.lines"}, {"$literal": 3}]},
                                    ]
                                }
                            }
                        ]
                    },
                ]
            },
            "basket.lines",
            "would have more elements than max_length=3",
        )
    ]
    assert guards(Shop.basket.lines.pop_last()) == [
        (
            {
                "$and": [
                    {"basket": {"$type": "object"}},
                    {
                        "$expr": {
                            "$and": [
                                {"$isArray": "$basket.lines"},
                                {"$gte": [{"$size": "$basket.lines"}, {"$literal": 2}]},
                            ]
                        }
                    },
                ]
            },
            "basket.lines",
            "would have fewer elements than min_length=1",
        )
    ]
    with pytest.raises(
        ValidationError, match=r"Shop\.baskets\[0\]\.lines: append\(\) cannot check max_length=3 of this"
    ):
        Shop.baskets[0].lines.append([Line(sku="x")])
    with pytest.raises(ValidationError, match=r"pop_first\(\) cannot check min_length=1 of this array"):
        Shop.baskets[0].lines.pop_first()


def test_elem_match() -> None:
    assert where(User.lines.elem_match(Line.sku == "x", Line.qty >= 2)) == {
        "lines": {"$elemMatch": {"sku": {"$eq": "x"}, "qty": {"$gte": 2}}}
    }
    assert where(User.lines.elem_match((Line.qty >= 2) & (Line.qty < 5))) == {
        "lines": {"$elemMatch": {"qty": {"$gte": 2, "$lt": 5}}}
    }
    assert where(User.lines.elem_match(lambda line: (line.sku == "x") | (line.qty == 0))) == {
        "lines": {"$elemMatch": {"$or": [{"sku": {"$eq": "x"}}, {"qty": {"$eq": 0}}]}}
    }
    assert where(User.tags.elem_match(lambda tag: (tag >= "a") & (tag < "b"))) == {
        "tags": {"$elemMatch": {"$gte": "a", "$lt": "b"}}
    }
    assert where(User.tags.elem_match(lambda tag: ~(tag == "a"))) == {"tags": {"$elemMatch": {"$not": {"$eq": "a"}}}}
    assert where(User.lines.elem_match(Line.parts.elem_match(lambda part: part > 3))) == {
        "lines": {"$elemMatch": {"parts": {"$elemMatch": {"$gt": 3}}}}
    }
    assert where(User.lines.elem_match(F("legacy") == 1)) == {"lines": {"$elemMatch": {"legacy": {"$eq": 1}}}}
    with pytest.raises(TypeError, match="combine with & only"):
        User.tags.elem_match(lambda tag: (tag == "a") | (tag == "b")).to_filter()
    with pytest.raises(TypeError, match="is a path of User documents"):
        User.lines.elem_match(User.email == "a").to_filter()
    with pytest.raises(TypeError, match="is not a field of the array's elements"):
        User.lines.elem_match(Address.city == "a").to_filter()
    with pytest.raises(ValueError, match="needs at least one condition"):
        User.lines.elem_match()
    with pytest.raises(TypeError, match="takes conditions"):
        User.lines.elem_match(lambda line: 3)  # type: ignore[arg-type,return-value]


def test_paths_through_arrays_match_any_element() -> None:
    assert where(User.lines.sku == "x") == {"lines.sku": {"$eq": "x"}}
    assert where(User.lines[0].qty > 1) == {"lines.0.qty": {"$gt": 1}}
    assert where(User.tags[2] == "c") == {"tags.2": {"$eq": "c"}}
    with pytest.raises(ValidationError, match=r"User\.lines\.qty: expected int"):
        _ = User.lines.qty == "x"


# ---- text ------------------------------------------------------------------------------------


def test_text_patterns_escape_their_text() -> None:
    assert where(User.email.starts_with("a.b*")) == {"email": {"$regex": "^a\\.b\\*"}}
    assert where(User.email.ends_with("(x)$")) == {"email": {"$regex": "\\(x\\)\\$\\z"}}
    assert where(User.email.contains_text("[q]", ignore_case=True)) == {"email": {"$regex": "\\[q\\]", "$options": "i"}}
    assert where(User.name.regex("^ad+a", ignore_case=True, multiline=True)) == {
        "n": {"$regex": "^ad+a", "$options": "im"}
    }
    assert where(User.color.starts_with("r")) == {"color": {"$regex": "^r"}}
    with pytest.raises(ValueError, match="NUL"):
        User.email.starts_with("a\0")
    with pytest.raises(TypeError, match="is for str fields"):
        User.age.starts_with("1")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="takes a str"):
        User.email.contains_text(3)  # type: ignore[arg-type]


# ---- combining -------------------------------------------------------------------------------


def test_conditions_combine() -> None:
    a, b, c = User.age > 1, User.email == "x", User.name == "y"
    assert where(a & b & c) == {"$and": [{"age": {"$gt": 1}}, {"email": {"$eq": "x"}}, {"n": {"$eq": "y"}}]}
    assert where(a | b) == {"$or": [{"age": {"$gt": 1}}, {"email": {"$eq": "x"}}]}
    assert where(~a) == {"age": {"$not": {"$gt": 1}}}
    assert where(~(a | b)) == {"$nor": [{"age": {"$gt": 1}}, {"email": {"$eq": "x"}}]}
    assert where(~(a & b)) == {"$nor": [{"$and": [{"age": {"$gt": 1}}, {"email": {"$eq": "x"}}]}]}
    assert ~~a is a
    assert where(bsonic.and_(a, b)) == where(a & b)
    assert where(bsonic.or_(a)) == where(a)
    assert where(bsonic.not_(a)) == where(~a)
    assert where(a & bsonic.raw_filter({"x": {"$gt": 1}})) == {"$and": [{"age": {"$gt": 1}}, {"x": {"$gt": 1}}]}
    assert where(~bsonic.raw_filter({"x": 1})) == {"$nor": [{"x": 1}]}
    with pytest.raises(ValueError, match="at least one"):
        bsonic.and_()
    with pytest.raises(TypeError, match="not a boolean"):
        bool(a)
    with pytest.raises(TypeError, match="not a boolean"):
        _ = a and b
    with pytest.raises(TypeError, match="expected a bsonic condition, got bool"):
        _ = a & True
    with pytest.raises(TypeError, match=r"expected a bsonic condition, got int$"):
        _ = a & 3  # pyright: ignore[reportOperatorIssue]
    with pytest.raises(
        TypeError, match=r"^expected a bsonic condition, got the path User\.age: compare it \(User\.age == value\)$"
    ):
        bsonic.and_(a, User.age)  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]


def test_or_of_no_conditions_matches_nothing_and_goes_away_when_combined() -> None:
    # A filter layer builds or_() from a list that may be empty (#620): it matches no document.
    a, b = User.age > 1, User.email == "x"
    nothing = bsonic.or_()
    assert where(nothing) == {"_id": {"$in": []}}
    assert where(bsonic.or_(*(User.email == email for email in []))) == {"_id": {"$in": []}}
    assert where(a | nothing) == where(nothing | a) == where(bsonic.or_(a, nothing)) == where(a)
    assert where((a & b) | nothing) == where(a & b)
    assert where(bsonic.or_(nothing, a, nothing, b)) == where(a | b)
    assert bsonic.or_(nothing, nothing) is nothing
    assert a & nothing is nothing
    assert nothing & a is nothing
    assert (a | b) & nothing is nothing
    assert bsonic.and_(a, nothing, b) is nothing
    assert bsonic.and_(nothing) is nothing
    # ~ of it matches every document, and ~~ gives it back.
    assert where(~nothing) == where(bsonic.not_(nothing)) == {"_id": {"$nin": []}}
    assert ~~nothing is nothing
    assert where(a | ~nothing) == {"$or": [{"age": {"$gt": 1}}, {"_id": {"$nin": []}}]}
    # Inside elem_match() too: no element is in an empty list.
    assert where(User.lines.elem_match(bsonic.or_())) == {"lines": {"$elemMatch": {"_id": {"$in": []}}}}
    assert where(User.lines.elem_match(~nothing)) == {"lines": {"$elemMatch": {"_id": {"$nin": []}}}}
    # On an array of values, the element itself: the field form would match no value, nor ~ of it every one.
    assert where(User.tags.elem_match(nothing)) == {"tags": {"$elemMatch": {"$in": []}}}
    assert where(User.tags.elem_match(~nothing)) == {"tags": {"$elemMatch": {"$nin": []}}}
    assert where(User.tags.elem_match(lambda tag: tag > "a", nothing)) == {"tags": {"$elemMatch": {"$in": []}}}
    assert where(User.tags.elem_match(lambda tag: tag > "a", ~nothing)) == {
        "tags": {"$elemMatch": {"$gt": "a", "$nin": []}}
    }
    assert compile_update([User.tags.pull(lambda tag: ~nothing)], User).update == {"$pull": {"tags": {"$nin": []}}}
    # In an array filter, whose keys start with the element's identifier, it matches no element.
    assert compile_update([User.lines.where(nothing).qty.set(5)], User).array_filters == [{"l0": {"$in": []}}]


def test_no_condition_and_bools_are_refused_with_how_to_match_nothing_or_everything() -> None:
    # and_() of none would match every document: a list of conditions left empty by mistake (of
    # what a user may see) must never open every document, so it stays refused (#620).
    with pytest.raises(
        ValueError, match=r"^and_\(\) needs at least one condition: .* call find\(\) without a condition"
    ):
        bsonic.and_()
    with pytest.raises(ValueError, match=r"bsonic\.or_\(\) of no conditions matches no document"):
        bsonic.and_(*[])
    # A bool is most likely a comparison of two values (3 == 3): refused, saying what to use instead.
    for value in (True, False):
        for build in (bsonic.and_, bsonic.or_, bsonic.not_, lambda value: (User.age > 1) | value):
            with pytest.raises(
                TypeError,
                match=r"got bool; did you compare two values rather than a path \(User\.age == 3\)\? To match no "
                r"document, pass bsonic\.or_\(\) \(of no conditions\); to match every document, call find\(\) "
                r"without a condition$",
            ):
                build(value)  # type: ignore[arg-type,operator]


def _chains(count: int) -> tuple[bsonic.Condition, bsonic.Condition, bsonic.Condition]:
    terms = [User.age == number for number in range(count)]
    left = right = alternatives = terms[0]
    for term in terms[1:]:
        left = left & term
        right = term & right
        alternatives = alternatives | term
    return left, right, alternatives


def _step_cost(left: bsonic.Condition, right: bsonic.Condition, alternatives: bsonic.Condition) -> float:
    # The fastest of several timings of one more &, & and | onto the chains: a loaded runner only
    # makes some of them slower.
    term = User.age == -1

    def step() -> None:
        left & term
        term & right
        alternatives | term

    return min(timeit.repeat(step, number=200, repeat=7))


def test_conditions_combined_one_at_a_time_take_linear_time() -> None:
    # Each & or | copied every part before it: 100,000 terms took 31 s, blocking the event loop.
    # Linear time means one more & or | costs the same however long the chain before it is
    # (~1.2 µs each for 100 or 50,000 terms; copying made the longer ~300 times slower), which a
    # slow runner cannot hide, where a bound on the whole loop failed on one that stalled.
    left, right, alternatives = _chains(50_000)
    assert _step_cost(left, right, alternatives) < 10 * _step_cost(*_chains(100))
    expected = [{"age": {"$eq": number}} for number in range(50_000)]
    assert where(left) == {"$and": expected}
    assert where(right) == {"$and": expected[::-1]}
    assert where(alternatives) == {"$or": expected}
    # a chain inside another junction, and junctions made of it, flatten as before
    a, b = User.email == "x", User.name == "y"
    assert where(a & left & b) == {"$and": [{"email": {"$eq": "x"}}, *expected, {"n": {"$eq": "y"}}]}
    assert where(bsonic.and_(left, a, left)) == {"$and": [*expected, {"email": {"$eq": "x"}}, *expected]}
    assert where(~alternatives) == {"$nor": expected}
    assert where(left | b) == {"$or": [{"$and": expected}, {"n": {"$eq": "y"}}]}


def test_a_long_chain_of_conditions_reads_the_same_from_threads() -> None:
    # A chain flattens when first read: threads reading it at once (free-threaded builds) agree.
    chain = User.age == 0
    for number in range(1, 2_000):
        chain = chain | (User.age == number)
    with ThreadPoolExecutor(8) as pool:
        found = list(pool.map(lambda _: where(chain), range(16)))
    assert found == [{"$or": [{"age": {"$eq": number}} for number in range(2_000)]}] * 16


def test_conditions_nested_deeper_than_a_filter_can_be_are_refused_as_they_combine() -> None:
    a, b = User.age > 1, User.email == "x"
    deepest: bsonic.Condition = a
    for level in range(100):  # | inside & inside | ...: each level holds the one before
        deepest = (deepest | b) if level % 2 else (deepest & b)
    assert where(deepest)  # 100 levels compile (more than a filter that is sent may hold)
    message = (
        r"^conditions nest more than 100 levels deep \(\| inside & inside \| \.\.\.\), deeper than a filter can be: "
        r"combine a list of conditions with bsonic\.and_\(\*conditions\) or bsonic\.or_\(\*conditions\)$"
    )
    for build in (
        lambda: deepest & b,
        lambda: b & deepest,
        lambda: bsonic.and_(b, deepest),
        lambda: ~deepest,
        lambda: bsonic.not_(deepest),
    ):
        with pytest.raises(InvalidDocumentError, match=message):
            build()
    assert where(deepest | b)  # an | of the top level's kind adds none
    lines: bsonic.Condition = Line.qty > 1
    for level in range(100):
        lines = (lines | (Line.sku == "x")) if level % 2 else (lines & (Line.sku == "x"))
    with pytest.raises(InvalidDocumentError, match=message):
        User.lines.elem_match(lines)

    def alternate(times: int) -> bsonic.Condition:
        condition: bsonic.Condition = a
        for level in range(times):
            condition = (condition | b) if level % 2 else (condition & b)
        return condition

    # Alternating 100,000 times raised a bare RecursionError when the filter compiled.
    with pytest.raises(InvalidDocumentError, match=message):
        alternate(100_000)


def test_a_dict_given_as_a_condition_points_at_typed_conditions_and_raw_filter() -> None:
    message = (
        'expected a bsonic condition, got a dict filter: write it as typed conditions (Customer.name == "Ada"; '
        'bsonic.attr(Customer.name) == "Ada" on pydantic models), or wrap a filter of constants in '
        "bsonic.raw_filter({...}); a value from a request never goes in a raw filter (bsonic guide "
        "moving-from-another-odm#raw-dict-filters-become-typed-conditions)"
    )
    for build in (
        lambda: bsonic.and_(User.age > 1, {"total": {"$gt": 0}}),  # type: ignore[arg-type]
        lambda: (User.age > 1) | {"total": 1},  # pyright: ignore[reportOperatorIssue]
        lambda: compile_filter({"name": "Ada"}, User),  # type: ignore[arg-type]
    ):
        with pytest.raises(TypeError) as caught:
            build()
        assert str(caught.value) == message


def test_repr_shows_the_filter() -> None:
    assert repr(User.age > 3) == "Condition({'age': {'$gt': 3}})"
    assert repr(Line.qty > 3) == "Condition({'qty': {'$gt': 3}})"  # relative paths too, in a repr
    assert repr(User.age.set(3)) == "UpdateAction({'$set': {'age': 3}})"


class Login(bsonic.Document):
    name: Attr[str] = field(default="")
    password: Attr[str] = field(default="", secret=True)


class Holder(bsonic.Document):
    login: Attr[Login | None] = field(default=None)


class Voucher(bsonic.Document):
    kind: Attr[Literal["voucher"]] = field(default="voucher")
    code: Attr[str] = field(default="", secret=True)


class Ticket(bsonic.Document):
    kind: Attr[Literal["ticket"]] = field(default="ticket")
    number: Attr[str] = field(default="")


class Seal(bsonic.Document):
    kind: Attr[Literal["seal"]] = field(default="seal")
    number: Attr[str] = field(default="", secret=True)


class Account(bsonic.Model, collection="accounts"):
    name: Attr[str] = field(default="")
    token: Attr[str] = field(default="", secret=True)
    flagged: Attr[bool] = field(default=False, secret=True)
    tokens: Attr[list[str]] = field(default_factory=list, secret=True)
    login: Attr[Login | None] = field(default=None)
    logins: Attr[list[Login]] = field(default_factory=list)
    holder: Attr[Holder | None] = field(default=None)
    holders: Attr[list[Holder]] = field(default_factory=list)
    payment: Attr[Card | Voucher | None] = field(default=None, discriminator="kind")
    pass_: Attr[Ticket | Seal | None] = field(default=None, discriminator="kind", stored_name="pass")


SENTINEL = "S3NTINEL"


def test_reprs_hide_the_values_of_secret_fields() -> None:
    login = Login(name="ada", password=SENTINEL)
    conditions = [
        Account.token == SENTINEL,
        Account.token.is_in([SENTINEL, "other"]),
        Account.token.starts_with(SENTINEL),
        Account.tokens.contains(SENTINEL),
        Account.tokens.elem_match(lambda token: token == SENTINEL),
        Account.login.password == SENTINEL,
        Account.login == login,
        Account.holder == Holder(login=login),
        Account.logins.elem_match(Login.password == SENTINEL),
        Account.logins.elem_match(lambda each: each.password == SENTINEL),
        Account.logins.elem_match(lambda each: each.password.starts_with(SENTINEL) & (each.name == "ada")),
        Account.logins.elem_match(lambda each: each == login),
        Account.holders.elem_match(lambda each: each.login.password == SENTINEL),
        Account.logins.contains(login),
        Account.payment == Voucher(code=SENTINEL),
        Account.payment.code == SENTINEL,
        (Account.name == "ada") & ~(Account.token == SENTINEL),
    ]
    for condition in conditions:
        shown = repr(condition)
        assert SENTINEL not in shown, shown
        assert "<secret>" in shown
        assert SENTINEL in repr(condition.to_filter())  # what is sent keeps the value
    assert repr(Account.token == SENTINEL) == "Condition({'token': {'$eq': <secret>}})"
    assert repr(Account.flagged == True) == "Condition({'flagged': {'$eq': <secret>}})"  # noqa: E712
    assert repr(Account.flagged.is_in([True])) == "Condition({'flagged': {'$in': <secret>}})"
    assert repr((Account.name == "ada") & (Account.token.exists())) == (
        "Condition({'$and': [{'name': {'$eq': 'ada'}}, {'token': {'$exists': True}}]})"
    )
    actions = [
        Account.token.set(SENTINEL),
        Account.tokens.push(SENTINEL),
        Account.tokens.pull(SENTINEL),
        Account.login.set(login),
        Account.login.password.set(SENTINEL),
        Account.logins.push(login),
        Account.logins.pull(Login.password == SENTINEL),
        Account.logins.pull(lambda each: each.password == SENTINEL),
    ]
    for action in actions:
        shown = repr(action)
        assert SENTINEL not in shown, shown
        assert "<secret>" in shown
    assert SENTINEL not in repr(Account.logins.where(Login.password == SENTINEL).name.set("x"))
    assert SENTINEL not in repr(Account.logins.where(lambda each: each.password == SENTINEL).name.set("x"))
    # The other fields of the element show.
    assert repr(Account.logins.elem_match(lambda each: each.name == "ada")) == (
        "Condition({'logins': {'$elemMatch': {'name': {'$eq': 'ada'}}}})"
    )
    assert repr(Account.token.set(SENTINEL)) == "UpdateAction({'$set': {'token': <secret>}})"
    assert repr(Account.name.set("ada")) == "UpdateAction({'$set': {'name': 'ada'}})"


def test_a_field_that_one_document_of_a_union_keeps_secret_is_secret_on_the_path() -> None:
    # Ticket.number is not secret, Seal.number is: the path stands for both.
    for shown in (
        repr(Account.pass_.number == SENTINEL),
        repr(Account.pass_.number.is_in([SENTINEL])),
        repr(Account.pass_.number.set(SENTINEL)),
    ):
        assert SENTINEL not in shown, shown
        assert "<secret>" in shown
    with pytest.raises(ValueError, match="is a secret field"):
        bsonic.path(Account, "pass.number", allow=(Account.pass_.number,))


class Box(bsonic.Document):
    nested: Attr[dict[str, dict[str, Login]]] = field(default_factory=dict)


class Vault(bsonic.Model, collection="vaults"):
    maps: Attr[list[dict[str, Login]]] = field(default_factory=list)
    boxes: Attr[list[Box]] = field(default_factory=list)
    grids: Attr[list[list[Login]]] = field(default_factory=list)


def test_secret_values_stay_hidden_in_dicts_and_arrays_of_the_element() -> None:
    shown = [
        repr(Vault.maps.elem_match(lambda each: each["a"].password == SENTINEL)),
        repr(Vault.boxes.elem_match(lambda each: each.nested["a"]["b"].password == SENTINEL)),
        repr(Vault.grids.elem_match(lambda each: each[0].password == SENTINEL)),
        repr(Vault.maps.pull(lambda each: each["a"].password == SENTINEL)),
        repr(Vault.boxes.pull(lambda each: each.nested["a"]["b"].password.starts_with(SENTINEL))),
        repr(Vault.maps.where(lambda each: each["a"].password == SENTINEL).set({})),
        repr(Vault.boxes.where(lambda each: each.nested["a"]["b"].password == SENTINEL).nested.set({})),
    ]
    for text in shown:
        assert SENTINEL not in text, text
        assert "<secret>" in text
    # The other fields show.
    assert repr(Vault.maps.elem_match(lambda each: each["a"].name == "ada")) == (
        "Condition({'maps': {'$elemMatch': {'a.name': {'$eq': 'ada'}}}})"
    )


def test_paths_through_documents_that_hold_secrets_cannot_be_allowed() -> None:
    for path in (Account.login, Account.holder, Account.holder.login, Account.logins, Account.payment):
        with pytest.raises(ValueError, match="holds a secret field"):
            bsonic.path(Account, "name", allow=(Account.name, path))
    assert str(bsonic.path(Account, "login.name", allow=(Account.login.name,))) == "login.name"


# ---- paths -----------------------------------------------------------------------------------


def test_nested_paths() -> None:
    assert where(User.address.city == "Oslo") == {"address.city": {"$eq": "Oslo"}}
    assert str(User.address.city) == "address.city"
    assert repr(User.address.city) == "User.address.city"
    assert where(User.address["size"] == 3) == {"address.size": {"$eq": 3}}
    assert callable(User.address.size)  # the method comes first
    assert where(User.labels["de"] > 1) == {"labels.de": {"$gt": 1}}
    assert where(User.payment.last4 == "1234") == {"payment.last4": {"$eq": "1234"}}
    assert where(User.payment.number > 3) == {"payment.number": {"$gt": 3}}
    assert where(User.meta.anything.deep == 1) == {"meta.anything.deep": {"$eq": 1}}
    with pytest.raises(
        AttributeError, match=r"Address has no field 'citty' \(User\.address\.citty\); did you mean 'city'"
    ):
        _ = User.address.citty
    with pytest.raises(AttributeError, match="is int \\| None, which has no fields; did you mean exists\\(\\)"):
        _ = User.age.exist


def test_other_odms_spellings_of_conditions_name_bsonics() -> None:
    cases = {
        "in_": "bsonic's is_in() matches one of the values: User.email.is_in([...])",
        "nin": "bsonic's not_in() matches none of the values: User.email.not_in([...])",
        "not_in_": "bsonic's not_in() matches none of the values: User.email.not_in([...])",
        "match": "bsonic's regex() matches a pattern: User.email.regex(pattern)",
        "startswith": "bsonic's starts_with() matches a prefix: User.email.starts_with(text, ignore_case=...)",
        "iendswith": "bsonic's ends_with() matches a suffix: User.email.ends_with(text, ignore_case=...)",
        "ilike": "bsonic's contains_text() matches a text inside: User.email.contains_text(text, ignore_case=...)",
        "gte": "bsonic's conditions are comparisons: User.email == value (!=, <, <=, >, >=)",
        "is_": "User.email == None matches null and missing (User.email != None the others)",
        "inc": "bsonic's increment() is that update action: User.email.increment(amount)",
    }
    for name, hint in cases.items():
        with pytest.raises(AttributeError) as caught:
            getattr(User.email, name)
        assert str(caught.value) == f"User.email is str, which has no fields; {hint}"
    with pytest.raises(AttributeError) as caught:
        _ = User.address.in_
    assert str(caught.value) == (
        "Address has no field 'in_' (User.address.in_); bsonic's is_in() matches one of the values: "
        "User.address.is_in([...])"
    )
    with pytest.raises(AttributeError) as caught:
        _ = bsonic.attr(Article.name).in_  # pyright: ignore[reportAttributeAccessIssue]
    assert str(caught.value).endswith("matches one of the values: bsonic.attr(Article.name).is_in([...])")


def test_other_odms_spellings_are_named_as_bsonic_spells_them_for_the_paths_type() -> None:
    with pytest.raises(AttributeError) as caught:
        _ = User.tags.in_
    assert str(caught.value) == (
        "User.tags is list[str], which has no fields; bsonic's contains_any() matches arrays that hold one of "
        "the values: User.tags.contains_any([...])"
    )
    with pytest.raises(AttributeError) as caught:
        _ = User.tags.nin
    assert str(caught.value).endswith("; ~User.tags.contains_any([...]) matches arrays that hold none of the values")
    for name in ("startswith", "match", "ilike"):  # str methods: refused for numbers and lists
        for path in (User.age, User.tags):
            with pytest.raises(AttributeError) as caught:
                getattr(path, name)
            assert str(caught.value).endswith("which has no fields")
    with pytest.raises(AttributeError) as caught:
        _ = User.email.all  # contains_all() is for arrays
    assert str(caught.value) == "User.email is str, which has no fields"
    with pytest.raises(AttributeError) as caught:
        _ = User.tags.all
    assert str(caught.value).endswith("User.tags.contains_all([...])")
    with pytest.raises(AttributeError) as caught:
        _ = User.age.in_
    assert str(caught.value).endswith("User.age.is_in([...])")


def test_a_list_compared_with_its_elements_points_at_contains() -> None:
    expected = "User.tags: expected list[str], got str"
    for build, hint in (
        (lambda: User.tags == "a", "to match documents whose User.tags holds it, use User.tags.contains(value)"),
        (
            lambda: User.tags != "a",
            "to match documents whose User.tags does not hold it, use ~User.tags.contains(value)",
        ),
        (
            lambda: User.tags.is_in(["a", "b"]),  # pyrefly: ignore[no-matching-overload]
            "to match documents whose User.tags holds one of them, use User.tags.contains_any(values) (every one of "
            "them: contains_all(values))",
        ),
        (
            lambda: User.tags.not_in(["a", None]),  # pyrefly: ignore[no-matching-overload]
            "to match documents whose User.tags holds none of them, use ~User.tags.contains_any(values)",
        ),
    ):
        with pytest.raises(ValidationError) as caught:
            build()
        assert str(caught.value) == f"{expected}; {hint}"
        assert [error.path for error in caught.value.errors] == ["tags"]
    with pytest.raises(ValidationError) as caught:
        _ = User.roles == "admin"  # a set: its elements too
    assert str(caught.value).endswith("whose User.roles holds it, use User.roles.contains(value)")
    with pytest.raises(ValidationError) as caught:
        _ = User.roles != "admin"
    assert str(caught.value).endswith("whose User.roles does not hold it, use ~User.roles.contains(value)")
    with pytest.raises(ValidationError) as caught:
        _ = bsonic.attr(Article.labels) == "featured"
    assert str(caught.value) == (
        "Article.labels: expected list[str], got str; to match documents whose Article.labels holds it, use "
        "bsonic.attr(Article.labels).contains(value)"
    )
    # What is not an element keeps the plain refusal.
    for build in (
        lambda: User.tags == 3,
        lambda: User.tags.is_in(["a", 3]),  # pyrefly: ignore[no-matching-overload]
        lambda: User.email == ["a"],
    ):
        with pytest.raises(ValidationError) as caught:
            build()
        assert "contains" not in str(caught.value)
    with pytest.raises(ValueError, match="keys must not start with"):
        _ = User.labels["$where"]
    with pytest.raises(ValueError, match="keys must not contain"):
        _ = User.labels["a.b"]
    with pytest.raises(ValueError, match="no negative indexes"):
        _ = User.tags[-1]
    with pytest.raises(TypeError, match="only lists and tuples have indexes"):
        _ = User.roles[0]
    with pytest.raises(TypeError, match="only dicts have keys"):
        _ = User.tags["a"]  # type: ignore[call-overload]


def test_paths_are_not_values() -> None:
    with pytest.raises(TypeError, match="not iterable"):
        list(User.tags)  # type: ignore[call-overload]
    with pytest.raises(TypeError, match="not a container"):
        _ = "a" in User.tags  # type: ignore[operator]
    assert {User.age: 1}[User.age] == 1  # hashed by identity


def test_relative_paths_belong_inside_elem_match() -> None:
    with pytest.raises(TypeError, match="relative to Line documents: use it inside elem_match"):
        (Line.sku == "x").to_filter()
    with pytest.raises(TypeError, match=r"is a path of Post, not of User$"):
        compile_filter(Post.title == "x", User)
    assert plain(compile_filter(User.email == "x", User)) == {"email": {"$eq": "x"}}


def test_a_path_of_a_sibling_model_names_the_path_of_their_abstract_base() -> None:
    class Shared(bsonic.Model, abstract=True):
        title: Attr[str]

    class Current(Shared, collection="current"):
        note: Attr[str] = field(default="")

    class Archived(Shared, collection="archived"):
        pass

    class PShared(bsonic.PydanticModel, abstract=True):
        title: str

    class PCurrent(PShared, collection="p_current"):
        pass

    class PArchived(PShared, collection="p_archived"):
        pass

    with pytest.raises(TypeError) as caught:
        compile_filter(Current.title == "x", Archived)
    assert str(caught.value) == (
        "Current.title is a path of Current, not of Archived; the path of their abstract base, Shared.title, is a "
        "path of both"
    )
    with pytest.raises(TypeError) as caught:
        compile_filter(bsonic.attr(PCurrent.title) == "x", PArchived)
    assert str(caught.value) == (
        "PCurrent.title is a path of PCurrent, not of PArchived; the path of their abstract base, "
        "bsonic.attr(PShared.title), is a path of both"
    )
    assert plain(compile_filter(Shared.title == "x", Archived)) == {"title": {"$eq": "x"}}
    with pytest.raises(TypeError, match=r"^Current\.note is a path of Current, not of Archived$"):  # the base has none
        compile_filter(Current.note == "x", Archived)
    # A sort names the base's path too, without the advice about references (which another model's path gets).
    client = bsonic.Client("mongodb://127.0.0.1:1/app")
    with pytest.raises(TypeError) as caught:
        Archived.find(client).sort(Current.title)
    assert str(caught.value) == (
        "Current.title is a path of Current, not of Archived; the path of their abstract base, Shared.title, is a "
        "path of both"
    )
    with pytest.raises(TypeError, match=r"not of Archived: a query orders \(and pages\) by the fields of Archived"):
        Archived.find(client).sort(Current.note)
    # The refused key decides: an unrelated model's path first gets the advice, whatever follows it.
    with pytest.raises(TypeError, match=r"^Post\.title is a path of Post, not of Archived: a query orders"):
        Archived.find(client).sort(Post.title, Current.title)
    with pytest.raises(TypeError, match=r"Shared\.title, is a path of both$"):
        Archived.find(client).sort(Current.title, Post.title)


def test_the_path_of_an_abstract_base_is_named_only_where_both_store_the_field_as_it_does() -> None:
    class Base(bsonic.Model, abstract=True):
        title: Attr[str] = field(default="")
        rank: Attr[str] = field(default="")
        body: Attr[str] = field(default="")

        @bsonic.stored
        def slug(self) -> str:
            return self.title.lower()

    class Live(Base, collection="hint_live"):
        pass

    class Old(Base, collection="hint_old"):
        title: Attr[str] = field(default="", stored_name="t")  # stored under another name
        rank: Attr[int] = field(default=0)  # pyrefly: ignore[bad-override]  # (of another type)

    # The base's path compiles to the base's stored name and checks the base's type: it would match
    # nothing in Old (title), or write a value its documents cannot read (rank).
    for path, value in ((Live.title, "x"), (Live.rank, "high")):
        with pytest.raises(TypeError) as caught:
            compile_filter(path == value, Old)
        assert str(caught.value) == f"{path!r} is a path of Live, not of Old"
    with pytest.raises(TypeError, match=r"Base\.body, is a path of both$"):  # declared alike: named
        compile_filter(Live.body == "x", Old)
    with pytest.raises(TypeError, match=r"Base\.slug, is a path of both$"):  # a stored property too
        compile_filter(Live.slug == "x", Old)
    # A sort gets what a path of a field the base lacks gets: what the query orders by.
    client = bsonic.Client("mongodb://127.0.0.1:1/app")
    with pytest.raises(TypeError, match=r"^Live\.title is a path of Live, not of Old: a query orders \(and pages\)"):
        Old.find(client).sort(Live.title)


class RedeclaredBase(bsonic.Model, abstract=True):
    title: Attr[str] = field(default="")
    rank: Attr[str] = field(default="")
    body: Attr[str] = field(default="")
    home: Attr[Town | None] = field(default=None)


class RedeclaredPost(RedeclaredBase, collection="unit_redeclared_posts"):
    title: Attr[str] = field(default="", stored_name="t")  # stored under another name
    rank: Attr[int] = field(default=0)  # pyrefly: ignore[bad-override]  # (of another type)
    body: Attr[str] = field(default="-")  # declared alike: another default only


class RedeclaredPet(bsonic.Model, collection="unit_redeclared_pets", type_attribute="kind"):
    name: Attr[str] = field(default="")
    age: Attr[int] = field(default=0)


class RedeclaredDog(RedeclaredPet, entity="dog"):
    name: Attr[str] = field(default="", stored_name="n")


class RedeclaredPuppy(RedeclaredDog, entity="puppy"):
    pass


def test_a_base_path_of_a_field_the_model_declares_again_differently_is_refused() -> None:
    # The base's path compiles to the base's stored name and checks the base's type: it would match
    # nothing in the model's documents (title), or write a value they cannot read back (rank).
    with pytest.raises(TypeError) as caught:
        compile_filter(RedeclaredBase.title == "x", RedeclaredPost)
    assert str(caught.value) == (
        "RedeclaredBase.title is a path of RedeclaredBase, whose title RedeclaredPost declares again (stored as 't', "
        "not 'title'): use RedeclaredPost.title"
    )
    with pytest.raises(TypeError) as caught:
        compile_update([RedeclaredBase.rank.set("high")], RedeclaredPost)
    assert str(caught.value) == (
        "RedeclaredBase.rank is a path of RedeclaredBase, whose rank RedeclaredPost declares again (of type int, "
        "not str): use RedeclaredPost.rank"
    )
    with pytest.raises(TypeError, match=r"use RedeclaredPost\.title$"):
        compile_sort([RedeclaredBase.title.desc()], RedeclaredPost)
    with pytest.raises(TypeError, match=r"use RedeclaredPost\.rank$"):
        compile_filter(RedeclaredBase.rank.exists(), RedeclaredPost)
    # The model's own paths, and the base's of fields declared alike (or not again), keep working.
    assert plain(compile_filter(RedeclaredPost.title == "x", RedeclaredPost)) == {"t": {"$eq": "x"}}
    assert plain(compile_filter(RedeclaredBase.body == "x", RedeclaredPost)) == {"body": {"$eq": "x"}}
    assert plain(compile_filter(RedeclaredBase.home.city == "x", RedeclaredPost)) == {"home.city": {"$eq": "x"}}
    assert plain(compile_filter(RedeclaredBase.id == ObjectId("0" * 24), RedeclaredPost)) == {
        "_id": {"$eq": ObjectId("0" * 24)}
    }
    # A polymorphic query: the subclass (and its own subclasses) the query is of reads its own field.
    with pytest.raises(TypeError, match=r"use RedeclaredDog\.name$"):
        compile_filter(RedeclaredPet.name == "x", RedeclaredDog)
    with pytest.raises(TypeError, match=r"whose name RedeclaredPuppy declares again .*: use RedeclaredPuppy\.name$"):
        compile_filter(RedeclaredPet.name == "x", RedeclaredPuppy)
    assert plain(compile_filter(RedeclaredDog.name == "x", RedeclaredPuppy)) == {"n": {"$eq": "x"}}
    assert plain(compile_filter(RedeclaredPet.age > 1, RedeclaredDog)) == {"age": {"$gt": 1}}


class OrderedPin(bsonic.Document):
    kind: Attr[Literal["pin"]] = field(default="pin")
    at: Attr[int] = field(default=0)


class OrderedNote(bsonic.Document):
    kind: Attr[Literal["note"]] = field(default="note")
    text: Attr[str] = field(default="")


class OrderedFlag(bsonic.Document):
    kind: Attr[Literal["flag"]] = field(default="flag")


def _pin_or_note(document: Any) -> type:
    return OrderedPin if "at" in document else OrderedNote


class WrittenOneWay(bsonic.Document):
    # (a union and a Literal that no other test declares: typing's cache of aliases is per process)
    kind: Attr[Literal["one-way"]] = field(default="one-way")
    either: Attr[bytes | Decimal] = field(default=b"")
    letter: Attr[Literal["m", "n"]] = field(default="m")
    amount: Attr[int | Decimal] = field(default=0)
    mark: Attr[OrderedPin | OrderedNote] = field(default_factory=OrderedPin)
    maybe: Attr[OrderedPin | OrderedNote | None] = field(default=None)
    marks: Attr[list[OrderedPin | OrderedNote]] = field(default_factory=list)
    named: Attr[dict[str, OrderedPin | OrderedNote]] = field(default_factory=dict)
    other: Attr[OrderedPin | OrderedNote] = field(default_factory=OrderedPin)
    picked: Attr[OrderedPin | OrderedNote] = field(default_factory=OrderedPin, discriminator=_pin_or_note)


class WrittenOtherWay(bsonic.Document):
    kind: Attr[Literal["other-way"]] = field(default="other-way")
    either: Attr[Decimal | bytes] = field(default=b"")
    letter: Attr[Literal["n", "m"]] = field(default="m")
    amount: Attr[Decimal | int] = field(default=0)
    mark: Attr[OrderedNote | OrderedPin] = field(default_factory=OrderedPin)
    maybe: Attr[OrderedNote | OrderedPin | None] = field(default=None)
    marks: Attr[list[OrderedNote | OrderedPin]] = field(default_factory=list)
    named: Attr[dict[str, OrderedNote | OrderedPin]] = field(default_factory=dict)
    other: Attr[OrderedFlag | OrderedPin] = field(default_factory=OrderedPin)  # (other members)
    picked: Attr[OrderedNote | OrderedPin] = field(default_factory=OrderedPin, discriminator=_pin_or_note)


class WrittenBothWays(bsonic.Model, collection="unit_written_both_ways"):
    box: Attr[WrittenOneWay | WrittenOtherWay | None] = field(default=None)
    boxes: Attr[list[WrittenOneWay | WrittenOtherWay]] = field(default_factory=list)


def test_a_field_whose_union_the_documents_of_a_union_write_in_another_order_has_a_path() -> None:
    # One type, its members or values written in another order: the path reads both, as in 0.7.1,
    # where typing's cache handed both classes one order.
    assert plain(compile_filter(WrittenBothWays.box.either == b"x", WrittenBothWays)) == {"box.either": {"$eq": b"x"}}
    assert plain(compile_filter(WrittenBothWays.box.letter == "n", WrittenBothWays)) == {"box.letter": {"$eq": "n"}}
    assert plain(compile_update([WrittenBothWays.boxes.each().either.set(b"y")], WrittenBothWays).update) == {
        "$set": {"boxes.$[].either": b"y"}
    }
    counted = expr.sum_of(WrittenBothWays.boxes, expr.cond(WrittenOneWay.letter == "n", then=1, otherwise=0))
    assert counted.to_expression()["$sum"]["$map"]["in"]["$cond"]["if"] == {"$eq": ["$$this.letter", {"$literal": "n"}]}
    # Unions of embedded documents, alone, optional, in lists and dicts.
    assert plain(compile_filter(WrittenBothWays.box.mark.at == 1, WrittenBothWays)) == {"box.mark.at": {"$eq": 1}}
    assert plain(compile_filter(WrittenBothWays.box.maybe.exists(), WrittenBothWays)) == {
        "box.maybe": {"$exists": True}
    }
    assert plain(compile_filter(WrittenBothWays.box.marks.exists(), WrittenBothWays)) == {
        "box.marks": {"$exists": True}
    }
    assert plain(compile_filter(WrittenBothWays.box.named.exists(), WrittenBothWays)) == {
        "box.named": {"$exists": True}
    }
    assert plain(compile_filter(WrittenBothWays.box.picked.exists(), WrittenBothWays)) == {
        "box.picked": {"$exists": True}
    }
    # Types that differ are still refused.
    for name in ("kind", "other"):
        with pytest.raises(TypeError, match=rf"declare '{name}' differently"):
            getattr(WrittenBothWays.box, name)


def test_a_base_path_of_a_field_the_model_narrows_is_taken() -> None:
    # A narrower type stores only values the base's type stores: the base's path reads them, as in 0.7.0.
    assert plain(compile_filter(NarrowedBase.kind == "a", NarrowedPost)) == {"kind": {"$eq": "a"}}
    assert plain(compile_filter(NarrowedBase.count == 1, NarrowedPost)) == {"count": {"$eq": 1}}
    assert plain(compile_filter(NarrowedBase.home.city == "x", NarrowedPost)) == {"home.city": {"$eq": "x"}}
    assert plain(compile_filter(NarrowedBase.tags.contains("x"), NarrowedPost)) == {"tags": {"$eq": "x"}}
    assert compile_sort([NarrowedBase.kind.desc()], NarrowedPost) == {"kind": -1}
    assert plain(compile_filter(NarrowedBase.owner.exists(), NarrowedPost)) == {"owner": {"$exists": True}}
    assert plain(compile_filter(NarrowedBase.status == "open", NarrowedPost)) == {"status": {"$eq": "open"}}
    assert plain(compile_filter(NarrowedBase.either == 1, NarrowedPost)) == {"either": {"$eq": 1}}
    assert plain(compile_filter(NarrowedBase.payload == 1, NarrowedPost)) == {"payload": {"$eq": 1}}
    for path, shown in (
        (NarrowedBase.required, "int | None, not int"),
        (NarrowedBase.mixed, "str | date, not str"),
        (NarrowedBase.letter, "Literal['c'], not Literal['a', 'b']"),
        (NarrowedBase.place, "NarrowedPlace | None, not Town | None"),
        (NarrowedBase.seen, "datetime | None, not datetime (epoch milliseconds) | None"),
        (NarrowedBase.stamp, "datetime (epoch milliseconds) | None, not Any | None"),
    ):
        with pytest.raises(TypeError, match=re.escape(f"(of type {shown})")):
            compile_filter(path.exists(), NarrowedPost)
    # Elements of another type, a reference to an unrelated model, a type that only shares a BSON type.
    with pytest.raises(TypeError, match=r"\(of type list\[int\], not list\[str\]\): use NarrowedPost\.marks$"):
        compile_filter(NarrowedBase.marks.contains("x"), NarrowedPost)
    with pytest.raises(TypeError, match=r"of type Ref\[NarrowedStranger\] \| None, not Ref\[NarrowedOwner\]"):
        compile_filter(NarrowedBase.other.exists(), NarrowedPost)
    with pytest.raises(TypeError, match=r"\(of type UUID, not bytes\): use NarrowedPost\.blob$"):
        compile_filter(NarrowedBase.blob == b"abc", NarrowedPost)
    # The hint of a path of a sibling names the abstract base where both narrow the field, and only then.
    with pytest.raises(TypeError, match=r"NarrowedBase\.kind, is a path of both$"):
        compile_filter(NarrowedPost.kind == "a", NarrowedNote)
    with pytest.raises(TypeError) as caught:
        compile_filter(NarrowedPost.marks.contains(1), NarrowedNote)
    assert str(caught.value) == "NarrowedPost.marks is a path of NarrowedPost, not of NarrowedNote"


async def test_an_update_through_a_base_path_checks_values_with_the_type_of_the_model() -> None:
    # The base's path checks the base's wider type: an update of the model checks the model's too,
    # on every update path and before any I/O, as the model's own path does (#553).
    from bsonic.testing import memory_client

    async with memory_client() as client:
        post = await NarrowedPost.create(client)
        posts = client.model(NarrowedPost)
        tx = client.transaction()
        batch = client.batch_writer()
        refused = re.escape("NarrowedPost.kind: expected Literal['a', 'b']")  # (as NarrowedPost.kind.set() refuses)
        zzz = NarrowedBase.kind.set("zzz")
        for write in (
            lambda: NarrowedPost.find(client, NarrowedPost.id == post.id).update(zzz),
            lambda: posts.update_many(NarrowedPost.id == post.id, zzz),
            lambda: posts.find_one_and_update(NarrowedPost.id == post.id, zzz),
            lambda: posts.update(post.id, zzz),
            lambda: posts.update(post, zzz),
            lambda: post.update(client, zzz),
            lambda: posts.update_many(NarrowedPost.id == ObjectId(), NarrowedBase.kind.set_on_insert("z"), upsert=True),
        ):
            with pytest.raises(ValidationError, match=refused):
                await write()
        for register in (
            lambda: batch.update(post, zzz),
            lambda: tx.update(post, zzz),
            lambda: tx.update(post.id, zzz, model=NarrowedPost),
            lambda: tx.update_many(NarrowedPost.id == post.id, zzz),
            lambda: tx.update_many(bsonic.raw_filter({"_id": post.id}), zzz, model=NarrowedPost),
        ):
            with pytest.raises(ValidationError, match=refused):
                register()
        # Every kind of action, and paths into the field, as the model's own path takes or refuses them.
        for action, message in (
            (lambda: NarrowedBase.count.set(None), "NarrowedPost.count: expected int, got None"),
            (lambda: NarrowedBase.tags.append(iter(["y", "z"])), "NarrowedPost.tags[*]: expected Literal['x', 'y']"),
            (lambda: NarrowedBase.status.set("ajar"), "NarrowedPost.status: expected NarrowedStatus"),
            (lambda: NarrowedBase.either.set(date(2026, 1, 1)), "NarrowedPost.either: expected int"),
            (lambda: NarrowedBase.payload.set("x"), "NarrowedPost.payload: expected int, got str"),
            (lambda: NarrowedBase.home.set(Town(city="x")), "NarrowedPost.home: expected NarrowedTown, got Town"),
        ):
            with pytest.raises((ValidationError, ValueError, TypeError), match=re.escape(message)):
                await posts.update(post, action())
        assert await NarrowedPost.get(client, post.id) == post  # nothing was written
        await posts.update(
            post,
            NarrowedBase.kind.set("b"),
            NarrowedBase.tags.append(iter(["y"])),
            NarrowedBase.count.increment(2),
            NarrowedBase.status.set("shut"),
            NarrowedBase.home.set(NarrowedTown(city="x")),
        )
        await posts.update(post, NarrowedBase.home.city.set("y"), NarrowedBase.tags.each().set("x"))
        found = await NarrowedPost.get(client, post.id)
        assert found is not None
        assert (found.kind, found.tags, found.count, found.status) == ("b", ["x"], 2, NarrowedStatus.SHUT)
        assert found.home == NarrowedTown(city="y")


def test_every_update_action_of_paths_records_how_it_was_built() -> None:
    # An update builds an action again through the path of a model that narrows its field (#553):
    # a method of Path that builds actions and is not recorded would raise there.
    from bsonic.expressions import _ACTIONS, Path

    built = {
        name
        for name, method in vars(Path).items()
        if not name.startswith("_")
        and callable(method)
        and "UpdateAction" in str(inspect.signature(getattr(method, "__wrapped__", method)).return_annotation)
    }
    assert built == set(_ACTIONS)
    assert all(hasattr(vars(Path)[name], "__wrapped__") for name in _ACTIONS)
    assert NarrowedBase.kind.set("a")._call[1] == ("a",)


class WideLine(bsonic.Document):
    sku: Attr[str] = field(default="")
    qty: Attr[int] = field(default=1)


class NarrowLine(WideLine):
    qty: Attr[Literal[1, 2]] = field(default=1)  # pyrefly: ignore[bad-override]


class LinesBase(bsonic.Model, abstract=True):
    lines: Attr[list[WideLine]] = field(default_factory=list)
    note: Attr[str] = field(default="")


class NarrowLines(LinesBase, collection="unit_narrow_lines"):
    lines: Attr[list[NarrowLine]] = field(default_factory=list)  # pyrefly: ignore[bad-override]
    note: Attr[Literal["", "x"]] = field(default="")  # pyrefly: ignore[bad-override]


async def test_actions_into_a_narrowed_field_are_built_again_through_the_models_path() -> None:
    # Paths into the field (where(), each(), an index), and the actions that take conditions,
    # sorts or keys, as NarrowLines's own paths build them (#553).
    from bsonic.testing import memory_client

    async with memory_client() as client:
        doc = await NarrowLines.create(client, lines=[NarrowLine(sku="a"), NarrowLine(sku="b")])
        many = client.model(NarrowLines)
        refused = re.escape("expected Literal[1, 2]")
        for action in (
            lambda: LinesBase.lines.where(WideLine.sku == "a").qty.set(3),
            lambda: LinesBase.lines.each().qty.set(3),
            lambda: LinesBase.lines[0].qty.set(3),
        ):
            with pytest.raises(ValidationError, match=refused):
                await many.update(doc, action())
        for action in (
            lambda: LinesBase.lines.append([WideLine(sku="d")]),
            lambda: LinesBase.lines.push(NarrowLine(sku="c"), WideLine(sku="d"), slice=-5),
        ):
            with pytest.raises(ValidationError, match=r"NarrowLines\.lines\[\*\]: expected NarrowLine, got WideLine"):
                await many.update(doc, action())
        await many.update(doc, LinesBase.lines.where(WideLine.sku == "a").qty.set(2))
        await many.update(doc, LinesBase.lines.pull(WideLine.sku == "b"))
        await many.update(doc, LinesBase.lines.push(NarrowLine(sku="c"), slice=-5, sort=WideLine.qty.desc()))
        await many.update(doc, LinesBase.note.rename_to("old_note"))
        found = await NarrowLines.get(client, doc.id)
        assert found is not None
        assert [(line.sku, line.qty) for line in found.lines] == [("a", 2), ("c", 1)]


class PurrPet(bsonic.Document):
    kind: Attr[Literal["cat"]] = field(default="cat")
    purr: Attr[int] = field(default=0)


class BarkPet(bsonic.Document):
    kind: Attr[Literal["dog"]] = field(default="dog")
    bark: Attr[int] = field(default=0)


class PetHome(bsonic.Model, collection="unit_pet_homes"):
    pet: Attr[PurrPet | BarkPet | None] = field(default=None, discriminator="kind")


class CatHome(PetHome, entity="cat_home"):
    pet: Attr[PurrPet | None] = field(default=None)  # pyrefly: ignore[bad-override]


def test_a_path_into_a_member_that_a_subclass_reached_leaves_out_is_refused() -> None:
    # CatHome's documents hold no BarkPet: the base's update would write a key their pet never reads.
    client = bsonic.Client("mongodb://127.0.0.1:1/app")
    with pytest.raises(AttributeError) as caught:
        client.model(PetHome)._plan_update_many(PetHome.id == ObjectId(), (PetHome.pet.bark.set(1),), False, "update")
    assert str(caught.value) == (
        "update() of PetHome: PetHome.pet.bark writes the documents of CatHome too, whose pet is PurrPet | None "
        "(CatHome.pet has no field stored as 'bark' (PetHome.pet.bark)): update them through client.model(CatHome), "
        "and the others through the model of each"
    )
    plan = client.model(PetHome)._plan_update_many(PetHome.id == ObjectId(), (PetHome.pet.purr.set(1),), False, "x")
    assert plan is not None


async def test_an_update_of_a_pydantic_model_checks_values_with_its_type() -> None:
    from bsonic.testing import memory_client

    class PKindBase(bsonic.PydanticModel, abstract=True):
        kind: str = "a"

    class PKinds(PKindBase, collection="unit_p_kinds"):
        kind: Literal["a", "b"] = "a"  # pyright: ignore[reportIncompatibleVariableOverride]

    async with memory_client() as client:
        doc = await PKinds.create(client)
        with pytest.raises(ValidationError, match=r"PKinds\.kind: Input should be 'a' or 'b'"):
            await PKinds.find(client, bsonic.attr(PKinds.id) == doc.id).update(bsonic.attr(PKindBase.kind).set("z"))
        await client.model(PKinds).update(doc, bsonic.attr(PKindBase.kind).set("b"))
        assert (await PKinds.get(client, doc.id)) == PKinds(id=doc.id, kind="b")


def test_a_pydantic_model_names_its_own_path_of_a_field_it_declares_again() -> None:
    from typing import Annotated

    class PTown(pydantic.BaseModel):
        city: str = ""

    class PBase(bsonic.PydanticModel, abstract=True):
        title: str = ""
        home: PTown | None = None

    class PPost(PBase, collection="unit_redeclared_p_posts"):
        title: Annotated[str, bsonic.StoredName("t")] = ""
        home: Annotated[PTown | None, bsonic.StoredName("h")] = None

    with pytest.raises(TypeError) as caught:
        compile_filter(bsonic.attr(PBase.title) == "x", PPost)
    assert str(caught.value) == (
        "PBase.title is a path of PBase, whose title PPost declares again (stored as 't', not 'title'): "
        "use bsonic.attr(PPost.title)"
    )
    # A path into the field: the rest of the path follows the model's.
    with pytest.raises(TypeError, match=r"use bsonic\.attr\(PPost\.home\)\.city$"):
        compile_filter(bsonic.attr(PBase.home).city == "x", PPost)
    assert plain(compile_filter(bsonic.attr(PPost.home).city == "x", PPost)) == {"h.city": {"$eq": "x"}}


async def test_queries_refuse_a_base_path_of_a_field_declared_again_before_any_io() -> None:
    from bsonic.testing import memory_client

    async with memory_client() as client:
        post = await RedeclaredPost.create(client, title="x", rank=3)
        with pytest.raises(TypeError, match=r"use RedeclaredPost\.title$"):
            await RedeclaredPost.find(client, RedeclaredBase.title == "x").all()
        with pytest.raises(TypeError, match=r"use RedeclaredPost\.rank$"):
            await RedeclaredPost.find(client, RedeclaredPost.id == post.id).update(RedeclaredBase.rank.set("high"))
        with pytest.raises(TypeError, match=r"use RedeclaredPost\.rank$"):
            await client.model(RedeclaredPost).update(post.id, RedeclaredBase.rank.set("high"))
        with pytest.raises(TypeError, match=r"use RedeclaredPost\.title$"):
            await RedeclaredPost.aggregate(client).match(RedeclaredBase.title == "x").all()
        assert await RedeclaredPost.get(client, post.id) == post  # nothing was written
        assert [found.id for found in await RedeclaredPost.find(client, RedeclaredPost.title == "x").all()] == [post.id]


def test_free_paths() -> None:
    assert where(F("legacy.code") == "x") == {"legacy.code": {"$eq": "x"}}
    assert where(F("tags")[0] == 1) == {"tags.0": {"$eq": 1}}
    assert repr(F("legacy.code")) == "F('legacy.code')"
    for bad in ("", "a..b", "$where", "a.$b", "a\0"):
        with pytest.raises(ValueError, match="each part of a path"):
            F(bad)  # type: ignore[arg-type]


def test_chosen_paths_go_through_an_allowlist() -> None:
    allow = (User.name, User.age, User.address.city)
    assert bsonic.path(User, "age", allow=allow) is User.age
    assert str(bsonic.path(User, "address.city", allow=allow)) == "address.city"
    with pytest.raises(
        ValueError, match=r"path\(\): the name is not one of the allowed paths of User \(name, age, address\.city\)"
    ):
        bsonic.path(User, "email", allow=allow)
    # The name comes from a request: never in the message, which ends up in logs.
    with pytest.raises(ValueError, match="the name is not one of") as caught:
        bsonic.path(User, "s3ntinel-572", allow=allow)
    assert "s3ntinel-572" not in str(caught.value)
    with pytest.raises(ValueError, match="secret field"):
        bsonic.path(User, "age", allow=(User.age, User.secret_hash))
    with pytest.raises(TypeError, match="is not a path of User"):
        bsonic.path(User, "title", allow=(Post.title,))


# ---- sorting ---------------------------------------------------------------------------------


def test_sort_keys() -> None:
    assert compile_sort([User.age.desc(), User.name, User.address.city.asc()], User) == {
        "age": -1,
        "n": 1,
        "address.city": 1,
    }
    assert repr(User.age.desc()) == "User.age.desc()"
    with pytest.raises(ValueError, match="given twice"):
        compile_sort([User.age, User.age.desc()])
    with pytest.raises(TypeError, match="relative to Line"):
        compile_sort([Line.qty])
    with pytest.raises(TypeError, match="for updates"):
        compile_sort([User.lines.each().qty])
    with pytest.raises(
        TypeError, match=r"sorting takes paths of the model .* got str: .*bsonic\.path\(User, name, allow="
    ):
        SortKey("age", 1)  # type: ignore[arg-type]


# ---- updates ---------------------------------------------------------------------------------


def test_update_actions() -> None:
    assert updated(User.name.set("Ada"), User.age.remove()) == {"$set": {"n": "Ada"}, "$unset": {"age": ""}}
    assert updated(User.score.increment(0.5), User.age.decrement(2)) == {"$inc": {"score": 0.5, "age": -2}}
    assert updated(User.score.add(2)) == {"$inc": {"score": 2.0}}
    assert updated(User.score.mul(3)) == {"$mul": {"score": 3.0}}
    assert updated(User.age.min(3), User.score.max(2.0)) == {"$min": {"age": 3}, "$max": {"score": 2.0}}
    assert updated(User.tags.append(["a", "b"])) == {"$push": {"tags": {"$each": ["a", "b"]}}}
    assert updated(User.tags.prepend(["a"])) == {"$push": {"tags": {"$each": ["a"], "$position": 0}}}
    assert updated(User.lines.push(Line(sku="x"), sort=Line.qty.desc(), slice=-3)) == {
        "$push": {"lines": {"$each": [{"sku": "x", "qty": 1, "parts": []}], "$sort": {"qty": -1}, "$slice": -3}}
    }
    assert updated(User.scores.push(1, 2, sort=-1)) == {"$push": {"scores": {"$each": [1, 2], "$sort": -1}}}
    each = [{"sku": "x", "qty": 1, "parts": []}]
    assert updated(User.lines.push(Line(sku="x"), sort=Line.sku)) == {
        "$push": {"lines": {"$each": each, "$sort": {"sku": 1}}}
    }
    assert updated(User.lines.push(Line(sku="x"), sort=Line.qty)) == {
        "$push": {"lines": {"$each": each, "$sort": {"qty": 1}}}
    }
    assert updated(User.lines.push(Line(sku="x"), sort=[Line.qty.desc(), Line.sku])) == {
        "$push": {"lines": {"$each": each, "$sort": {"qty": -1, "sku": 1}}}
    }
    assert updated(User.roles.add({"a"})) == {"$addToSet": {"roles": {"$each": ["a"]}}}
    assert updated(User.roles.discard({"a"})) == {"$pull": {"roles": {"$in": ["a"]}}}
    assert updated(User.tags.pull("x")) == {"$pull": {"tags": {"$eq": "x"}}}
    assert updated(User.lines.pull(Line.qty == 0)) == {"$pull": {"lines": {"qty": {"$eq": 0}}}}
    assert updated(User.lines.pull(lambda line: (line.qty == 0) & (line.sku == "x"))) == {
        "$pull": {"lines": {"qty": {"$eq": 0}, "sku": {"$eq": "x"}}}
    }
    assert updated(User.tags.pull(lambda tag: tag.starts_with("x"))) == {"$pull": {"tags": {"$regex": "^x"}}}
    # A condition on the element itself never starts with $not, which servers refuse there (#639).
    assert updated(User.tags.pull(lambda tag: ~(tag == "x"))) == {"$pull": {"tags": {"$nin": [], "$not": {"$eq": "x"}}}}
    assert updated(User.tags.pull(lambda tag: ~(tag == "x") & (tag > "a"))) == {
        "$pull": {"tags": {"$gt": "a", "$not": {"$eq": "x"}}}
    }
    assert updated(User.tags.pull(lambda tag: (tag > "a") & ~(tag == "x"))) == {
        "$pull": {"tags": {"$gt": "a", "$not": {"$eq": "x"}}}
    }
    assert list(updated(User.tags.pull(lambda tag: ~(tag == "x") & (tag > "a")))["$pull"]["tags"]) == ["$gt", "$not"]
    assert updated(User.tags.pop_first(), User.lines.pop_last()) == {"$pop": {"tags": -1, "lines": 1}}
    assert updated(User.name.set_on_insert("Ada")) == {"$setOnInsert": {"n": "Ada"}}
    assert updated(User.session.increment(timedelta(seconds=2))) == {"$inc": {"session": 2000}}
    assert updated(User.balance.decrement(Decimal("1.5"))) == {"$inc": {"balance": Decimal("-1.5")}}
    assert updated(User.address.set(Address(street="S"))) == {
        "$set": {"address": {"street": "S", "city": "Oslo", "size": 0}}
    }


def test_set_validates_the_field() -> None:
    with pytest.raises(ValidationError, match=r"^User\.age: must be >= 0$"):
        User.age.set(-1)
    with pytest.raises(ValidationError, match="must be >= 0"):
        User.age.min(-1)
    with pytest.raises(ValidationError, match="expected int, got float"):
        User.age.increment(0.5)  # type: ignore[call-overload]
    with pytest.raises(ValidationError, match="must have a length of at most 5"):
        User.tags.set(["a"] * 6)
    with pytest.raises(ValidationError, match=r"User\.lines\[0\]\.qty: must be >= 0"):
        User.lines[0].qty.set(-1)


def test_positional_updates() -> None:
    compiled = compile_update([User.lines.where(Line.sku == "x").qty.set(0)])
    assert plain(compiled.update) == {"$set": {"lines.$[l0].qty": 0}}
    assert plain(compiled.array_filters) == [{"l0.sku": {"$eq": "x"}}]
    compiled = compile_update(
        [User.lines.where(lambda line: (line.qty > 1) & (line.qty < 9)).parts.where(lambda part: part >= 3).set(1)]
    )
    assert plain(compiled.update) == {"$set": {"lines.$[l0].parts.$[l1]": 1}}
    assert plain(compiled.array_filters) == [{"l0.qty": {"$gt": 1, "$lt": 9}}, {"l1": {"$gte": 3}}]
    assert compiled.guards == []
    lines = User.lines.where(Line.sku == "x")
    compiled = compile_update([lines.qty.set(0), lines.sku.set("y")])
    assert plain(compiled.update) == {"$set": {"lines.$[l0].qty": 0, "lines.$[l0].sku": "y"}}
    assert len(compiled.array_filters) == 1
    assert updated(User.lines.each().qty.increment(2)) == {"$inc": {"lines.$[].qty": 2}}
    with pytest.raises(TypeError, match="names elements for updates"):
        (User.lines.each().qty == 1).to_filter()
    with pytest.raises(TypeError, match="is a path of User documents"):
        User.lines.where(User.email == "x")


def test_guards_keep_bounds_that_depend_on_the_stored_value() -> None:
    assert guards(User.age.decrement(5)) == [({"age": {"$gte": 5}}, "age", "would be below its bound ge=0")]
    # A document without the field (read as its default) gets the amount, which keeps the bounds.
    assert guards(User.age.increment(10)) == [
        ({"$or": [{"age": {"$lte": 140}}, {"age": {"$exists": False}}]}, "age", "would be above its bound le=150")
    ]
    assert guards(User.age.increment(-1)) == [({"age": {"$gte": 1}}, "age", "would be below its bound ge=0")]
    assert guards(User.session.increment(timedelta(minutes=1))) == [
        (
            {"$or": [{"session": {"$lte": 3540000}}, {"session": {"$exists": False}}]},
            "session",
            "would be above its bound le=datetime.timedelta(seconds=3600)",
        )
    ]
    assert guards(User.balance.decrement(Decimal("2.5"))) == [
        ({"balance": {"$gte": Decimal("2.5")}}, "balance", "would be below its bound ge=0")
    ]
    assert guards(User.score.increment(1)) == []
    assert guards(User.tags.append(["a", "b"])) == [
        ({"tags.3": {"$exists": False}}, "tags", "would have more elements than max_length=5")
    ]
    assert guards(User.tags.push("a", slice=-5)) == []
    assert guards(User.scores.pop_first()) == [
        ({"scores.1": {"$exists": True}}, "scores", "would have fewer elements than min_length=1")
    ]


class Level(bsonic.Model, collection="levels"):
    level: Attr[int] = field(default=5, ge=5)
    wait: Attr[timedelta] = field(default=timedelta(seconds=10), ge=timedelta(seconds=5), le=timedelta(minutes=1))
    pair: Attr[list[str]] = field(default_factory=lambda: ["a", "b"], min_length=2)
    ranged: Attr[list[str]] = field(default_factory=lambda: ["a", "b"], min_length=2, max_length=5)
    roles: Attr[set[str]] = field(default_factory=lambda: {"a", "b"}, min_length=2)
    needed: Attr[int] = field(ge=5)
    count: Attr[int] = field(default=0)
    notes: Attr[list[str]] = field(default_factory=list)


class Span(bsonic.Document):
    wait: Attr[timedelta] = field(
        default=timedelta(days=1, seconds=1), ge=timedelta(days=1, seconds=1), le=timedelta(days=2, seconds=1)
    )


class Spans(bsonic.Model, collection="spans"):
    items: Attr[list[Span]] = field(default_factory=list)
    one: Attr[Span] = field(default_factory=Span)


def test_guards_leave_out_documents_without_the_field_where_the_amount_alone_breaks_a_bound() -> None:
    # $inc of a field that a document lacks stores the amount, and $push or $addToSet the elements
    # added: a document without the field (read as its default) would get what the field refuses.
    assert guards(Level.level.increment(1)) == [
        (
            {"level": {"$exists": True}},
            "level",
            "a document without it (read as its default) would store 1, out of its bound ge=5",
        )
    ]
    assert guards(Level.level.increment(5)) == []  # 5 keeps ge=5
    assert guards(Level.needed.increment(1)) == []  # required: every document has it
    # A field that declares no bounds, or no length, takes no guard: any amount, any elements.
    assert guards(Level.count.increment(-1)) == guards(Level.count.decrement(10**12)) == []
    assert guards(Level.notes.add_to_set(["x", "x"])) == guards(Level.notes.append(["x"])) == []
    assert guards(Level.wait.increment(timedelta(seconds=1))) == [
        (
            {"wait": {"$lte": 59000}},
            "wait",
            "would be above its bound le=datetime.timedelta(seconds=60), or a document without it (read as its "
            "default) would store datetime.timedelta(seconds=1), out of its bound ge=datetime.timedelta(seconds=5)",
        )
    ]
    # A bound whose repr holds spaces is told apart whole.
    assert guards(Spans.one.wait.increment(timedelta(seconds=1)))[0][2] == (
        "would be above its bound le=datetime.timedelta(days=2, seconds=1), or a document without it (read as its "
        "default) would store datetime.timedelta(seconds=1), out of its bound ge=datetime.timedelta(days=1, seconds=1)"
    )
    with pytest.raises(
        bsonic.ValidationError, match=re.escape("the bounds (le=datetime.timedelta(days=2, seconds=1)) cannot")
    ):
        Spans.items.each().wait.increment(timedelta(seconds=1))
    assert guards(Level.pair.append(["x"])) == [
        (
            {"pair": {"$exists": True}},
            "pair",
            "a document without it (read as its default) would store 1 element, fewer than min_length=2",
        )
    ]
    assert guards(Level.pair.append(["x", "y"])) == []
    # Either reason may be why the guard failed: a full list, or one that a document lacks.
    assert guards(Level.ranged.append(["x"]))[0][2] == (
        "would have more elements than max_length=5, or a document without it (read as its default) would store 1 "
        "element, fewer than min_length=2"
    )
    assert guards(Level.pair.add_to_set(["x", "x"])) == [
        (
            {"pair": {"$exists": True}},
            "pair",
            "a document without it (read as its default) would store 1 element, fewer than min_length=2",
        )
    ]
    assert guards(Level.roles.add(["x"]))[0][0] == {"roles": {"$exists": True}}


class Moved(bsonic.Document):
    count: Attr[int] = field(default=0, read_names=("n",))


class Tally(bsonic.Model, collection="tallies"):
    points: Attr[int] = field(default=0, stored_name="p", read_names=("pts", "score"))
    moved: Attr[Moved] = field(default_factory=Moved)
    lines: Attr[list[Moved]] = field(default_factory=list)


def test_actions_that_read_a_field_with_old_names_need_its_key_or_none_of_them() -> None:
    # Reads take an old key where the document lacks the field's: an operator would change the
    # field's key alone, as if the document had no value.
    message = "the document holds it under an old name (pts, score), which the update would not read"
    old = {"$or": [{"p": {"$exists": True}}, {"$and": [{"pts": {"$exists": False}}, {"score": {"$exists": False}}]}]}
    for action in (Tally.points.increment(), Tally.points.max(3), Tally.points.min(3)):
        assert [(condition, path, text.partition(":")[0]) for condition, path, text in guards(action)] == [
            (old, "points", message)
        ]
    assert guards(Tally.points.set(3)) == []  # reads take the key it writes
    ((condition, path, _),) = guards(Tally.moved.count.increment())[1:]
    assert (condition, path) == (
        {"$or": [{"moved.count": {"$exists": True}}, {"moved.n": {"$exists": False}}]},
        "moved.count",
    )
    assert guards(Tally.lines.each().count.increment()) == []  # (no filter names those elements)
    # remove() takes the old keys too: reads would give their value rather than the default.
    assert compile_update([Tally.points.remove()], Tally).update == {"$unset": {"p": "", "pts": "", "score": ""}}
    assert compile_update([Tally.moved.count.remove()], Tally).update == {"$unset": {"moved.count": "", "moved.n": ""}}
    # So does a remove() beside an expression, which makes the update a pipeline.
    pipeline: Any = compile_update([Tally.points.remove(), Tally.moved.count.set(Tally.moved.count + 1)], Tally).update
    assert pipeline[-1] == {"$unset": ["p", "pts", "score"]}


def test_guards_keep_embedded_documents_whole() -> None:
    assert guards(User.address.city.set("Bergen")) == [
        ({"address": {"$type": "object"}}, "address.city", "the document that holds the field is missing or null")
    ]
    assert guards(User.tags[1].set("q")) == [
        ({"tags.1": {"$exists": True}}, "tags[1]", "the array has no such element")
    ]
    assert guards(User.lines[0].qty.set(1)) == [
        ({"lines.0": {"$type": "object"}}, "lines[0].qty", "the document that holds the field is missing or null")
    ]
    assert guards(User.lines.each().qty.set(1)) == []


class Extra(bsonic.Document):
    extra: Attr[Any] = field(default=None)


class Profile(bsonic.Model, collection="profiles"):
    settings: Attr[Any] = field(default=None)
    data: Attr[dict[str, Any]] = field(default_factory=dict)
    items: Attr[list[Extra]] = field(default_factory=list)


def test_keys_of_values_of_any_type_never_name_elements_of_an_array() -> None:
    # A key of a value of any type ("5", which a request may choose) is a key of a document: on an
    # array, MongoDB would read it as an index (and pad the array up to it). The guard takes only a
    # document, which an array of documents also matches by its elements unless it says it is not one.
    document = {"$type": "object", "$not": {"$type": "array"}}
    message = "the value that holds the key is missing, null or not a document (an array, say)"
    assert guards(Profile.settings["5"].set(1)) == [({"settings": document}, "settings['5']", message)]
    assert guards(Profile.data["k"]["5"].increment()) == [({"data.k": document}, "data['k']['5']", message)]
    assert guards(Profile.items[0].extra["5"].remove()) == [
        ({"items.0.extra": document}, "items[0].extra['5']", message)
    ]
    # A document that a field declares holds its fields as before.
    assert guards(Profile.data["k"].set(1)) == [
        ({"data": {"$type": "object"}}, "data['k']", "the document that holds the field is missing or null")
    ]
    # each() and where() change the elements whose value is not an array.
    compiled = compile_update([Profile.items.each().extra["5"].set(1)])
    assert plain(compiled.update) == {"$set": {"items.$[l0].extra.5": 1}}
    assert plain(compiled.array_filters) == [{"l0.extra": {"$not": {"$type": "array"}}}]
    assert compiled.guards == []
    compiled = compile_update([Profile.items.where(Extra.extra == 1).extra["5"].set(1)])
    assert plain(compiled.update) == {"$set": {"items.$[l0].extra.5": 1}}
    assert plain(compiled.array_filters) == [{"l0.extra": {"$eq": 1, "$not": {"$type": "array"}}}]
    compiled = compile_update([Profile.settings.each()["5"].set(1)])
    assert plain(compiled.update) == {"$set": {"settings.$[l0].5": 1}}
    assert plain(compiled.array_filters) == [{"l0": {"$not": {"$type": "array"}}}]
    # A field of the elements is as before.
    assert plain(compile_update([Profile.items.each().extra.set(1)]).update) == {"$set": {"items.$[].extra": 1}}
    # Every value of any type on the way holds a key, which an array would read as an index too.
    assert guards(Profile.settings["5"]["b"].set(1)) == [
        ({"$and": [{"settings": document}, {"settings.5": document}]}, "settings['5']['b']", message)
    ]
    compiled = compile_update([Profile.items.each().extra["5"]["b"].set(1)])
    assert plain(compiled.update) == {"$set": {"items.$[l0].extra.5.b": 1}}
    assert plain(compiled.array_filters) == [
        {"l0.extra": {"$not": {"$type": "array"}}, "l0.extra.5": {"$not": {"$type": "array"}}}
    ]
    compiled = compile_update([Profile.settings["5"].each()["b"].set(1)])
    assert plain(compiled.update) == {"$set": {"settings.5.$[l0].b": 1}}
    assert plain(compiled.array_filters) == [{"l0": {"$not": {"$type": "array"}}}]
    assert [condition.to_filter() for condition, _ in compiled.guards] == [{"settings": document}]
    # F() names keys that no field declares, whose values bsonic knows nothing of: as before.
    compiled = compile_update([bsonic.F("legacy").each().qty.set(1)])
    assert plain(compiled.update) == {"$set": {"legacy.$[].qty": 1}}
    assert compiled.array_filters == []
    assert compiled.guards == []


class Wallet(bsonic.Model, collection="wallets"):
    payments: Attr[list[Card | Invoice]] = field(default_factory=list)  # the discriminator kind, inferred
    by_name: Attr[dict[str, Card | Invoice]] = field(default_factory=dict)


def test_guards_keep_a_part_of_one_member_of_a_union_in_documents_that_hold_it() -> None:
    card = (
        "the document's payment is an Invoice (by its kind), and last4 is a field of Card: set User.payment whole, to "
        "a Card"
    )
    # The member's guard comes first, and passes a document without the union (the next guard says so).
    absent = {"payment": {"$not": {"$type": "object"}}}
    assert guards(User.payment.last4.set("1234")) == [
        ({"$or": [absent, {"payment.kind": {"$in": ["card"]}}]}, "payment.last4", card),
        ({"payment": {"$type": "object"}}, "payment.last4", "the document that holds the field is missing or null"),
    ]
    assert guards(User.payment.number.increment())[:1] == [
        (
            {"$or": [absent, {"payment.kind": {"$in": ["invoice"]}}]},
            "payment.number",
            "the document's payment is a Card (by its kind), and number is a field of Invoice: set User.payment "
            "whole, to an Invoice",
        )
    ]
    # In a computed update too: before the guards of the fields its expression reads, and its own.
    assert [(condition, field) for condition, field, _ in guards(User.payment.last4.set(User.name))] == [
        ({"$or": [absent, {"payment.kind": {"$in": ["card"]}}]}, "payment.last4"),
        ({"n": {"$exists": True}}, "name"),
        ({"payment": {"$type": "object"}}, "payment.last4"),
    ]
    assert [condition for condition, _, _ in guards(Wallet.payments[2].last4.set("1"))][:1] == [
        {"$or": [{"payments.2": {"$not": {"$type": "object"}}}, {"payments.2.kind": {"$in": ["card"]}}]}
    ]
    assert [condition for condition, _, _ in guards(Wallet.by_name["a"].number.set(1))][:1] == [
        {"$or": [{"by_name.a": {"$not": {"$type": "object"}}}, {"by_name.a.kind": {"$in": ["invoice"]}}]}
    ]
    # each() and where() change the elements that hold the member.
    compiled = compile_update([Wallet.payments.each().last4.set("0")])
    assert plain(compiled.update) == {"$set": {"payments.$[l0].last4": "0"}}
    assert plain(compiled.array_filters) == [{"l0.kind": {"$in": ["card"]}}]
    assert compiled.guards == []
    compiled = compile_update([Wallet.payments.where(Invoice.number > 1).number.set(0)])
    assert plain(compiled.array_filters) == [{"l0.number": {"$gt": 1}, "l0.kind": {"$in": ["invoice"]}}]
    # Conditions as before.
    assert where(User.payment.last4 == "1234") == {"payment.last4": {"$eq": "1234"}}


class Shelf(bsonic.Document):
    counts: Attr[dict[str, int]] = field(default_factory=dict, max_length=2)


class Store(bsonic.Model, collection="stores"):
    counts: Attr[dict[str, int]] = field(default_factory=dict, max_length=2)
    lists: Attr[dict[str, list[int]]] = field(default_factory=dict, max_length=2)
    times: Attr[dict[str, datetime]] = field(default_factory=dict, max_length=2)
    free: Attr[dict[str, int]] = field(default_factory=dict)
    shelf: Attr[Shelf | None] = field(default=None)
    shelves: Attr[list[Shelf]] = field(default_factory=list)


def _key_room(dict_key: str, key: str, length: int) -> dict[str, Any]:
    count = {"$size": {"$objectToArray": {"$ifNull": [f"${dict_key}", {"$literal": {}}]}}}
    return {"$or": [{f"{dict_key}.{key}": {"$exists": True}}, {"$expr": {"$lt": [count, {"$literal": length}]}}]}


def test_key_actions_keep_the_max_length_of_a_dict() -> None:
    # An action that may add a key to a dict with max_length= checks in the filter that the dict
    # holds the key already, or has room for it.
    holder = ({"counts": {"$type": "object"}}, "counts['c']", "the document that holds the field is missing or null")
    room = (_key_room("counts", "c", 2), "counts", "would have more keys than max_length=2")
    key = Store.counts["c"]
    for action in (key.set(1), key.increment(), key.decrement(2), key.min(1), key.max(1), key.mul(2)):
        assert guards(action) == [holder, room]
    lists = (_key_room("lists", "c", 2), "lists", "would have more keys than max_length=2")
    assert guards(Store.lists["c"].append([1]))[1:] == [lists]
    assert guards(Store.lists["c"].add_to_set([1]))[1:] == [lists]
    assert guards(Store.times["c"].set_now())[1:] == [(_key_room("times", "c", 2), "times", room[2])]
    # A value MongoDB computes (a pipeline update) too.
    assert guards(key.set(Store.counts["a"].if_null(0)))[1:] == [room]
    # Inside an embedded document, the dict's path from the top.
    assert guards(Store.shelf.counts["c"].set(1))[1:] == [
        (_key_room("shelf.counts", "c", 2), "shelf.counts", "would have more keys than max_length=2")
    ]
    # What adds no key, and dicts without max_length=, take no such guard.
    for action in (key.remove(), Store.lists["c"].pull(1), Store.lists["c"].pop_last(), Store.free["c"].set(1)):
        assert len(guards(action)) <= 1
    assert guards(key.set_on_insert(1)) == []
    # $expr reads no dict that an array holds.
    with pytest.raises(ValidationError, match=r"set\(\) cannot check max_length=2 of shelves\[0\]\.counts"):
        Store.shelves[0].counts["c"].set(1)
    with pytest.raises(ValidationError, match=r"increment\(\) cannot check max_length=2 of shelves\.each\(\)"):
        Store.shelves.each().counts["c"].increment()


def test_updates_refused_before_any_request() -> None:
    with pytest.raises(TypeError, match="the id cannot change once stored"):
        User.id.set(ObjectId())
    with pytest.raises(TypeError, match="bsonic sets version on every update"):
        User.revision.set("x")
    with pytest.raises(TypeError, match="bsonic sets updated_at on every update"):
        User.updated.remove()
    with pytest.raises(ValidationError, match="the field is required"):
        User.email.remove()
    with pytest.raises(ValidationError, match="leaves a null in the array; use pull"):
        User.tags[0].remove()
    with pytest.raises(ValidationError, match="pull\\(\\) cannot check min_length=1"):
        User.scores.pull(1)
    with pytest.raises(ValidationError, match="mul\\(\\) of a field with bounds"):
        User.age.mul(2)
    with pytest.raises(ValidationError, match="append\\(\\) of 6 elements exceeds max_length=5"):
        User.tags.append(["a"] * 6)
    with pytest.raises(ValidationError, match="keeps fewer elements than min_length=1"):
        User.scores.push(1, slice=0)
    with pytest.raises(TypeError, match=r"takes 1, -1, or paths of the elements, got 1\.0"):
        User.tags.push("a", sort=1.0)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="got True"):
        User.tags.push("a", sort=True)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="goes through an array"):
        User.lines.sku.set("x")
    with pytest.raises(ValidationError, match="cannot be checked in several elements at once"):
        User.lines.each().qty.decrement()
    with pytest.raises(TypeError, match="use add\\(\\) and discard\\(\\) on sets"):
        User.roles.append(["a"])  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="is for numbers"):
        User.email.increment()  # type: ignore[call-overload]


def test_overlapping_actions_are_refused() -> None:
    with pytest.raises(ValueError, match="change the same field"):
        compile_update([User.address.set(None), User.address.city.set("x")])
    with pytest.raises(ValueError, match="change the same field"):
        compile_update([User.age.set(1), User.age.increment()])
    with pytest.raises(ValueError, match="change the same field"):
        compile_update([User.lines.each().qty.set(1), User.lines[0].qty.set(2)])
    with pytest.raises(ValueError, match="change the same field"):
        compile_update([User.age.set(1), bsonic.raw_update({"$inc": {"age": 1}})])
    with pytest.raises(ValueError, match="at least one action"):
        compile_update([])


def test_raw_updates_and_pipelines() -> None:
    assert updated(bsonic.raw_update({"$currentDate": {"seen": True}}), User.email.set("x")) == {
        "$currentDate": {"seen": True},
        "$set": {"email": "x"},
    }
    with pytest.raises(ValueError, match="is not an update operator"):
        bsonic.raw_update({"seen": {"a": 1}})
    pipeline = bsonic.raw_pipeline([{"$match": {"a": 1}}, {"$limit": 2}])
    assert pipeline.stages == ({"$match": {"a": 1}}, {"$limit": 2})
    with pytest.raises(ValueError, match="one key"):
        bsonic.raw_pipeline([{"$match": {}, "$limit": 1}])
    with pytest.raises(ValueError, match="is not a stage"):
        bsonic.raw_pipeline([{"match": {}}])


# ---- add_to_set, set_now, rename_to and rename_from -----------------------------------------------


def test_add_to_set_adds_the_values_a_list_lacks() -> None:
    assert updated(User.tags.add_to_set(["a"])) == {"$addToSet": {"tags": {"$each": ["a"]}}}
    assert updated(User.tags.add_to_set(["a", "b"])) == {"$addToSet": {"tags": {"$each": ["a", "b"]}}}
    assert updated(User.lines.add_to_set([Line(sku="x")])) == {
        "$addToSet": {"lines": {"$each": [{"sku": "x", "qty": 1, "parts": []}]}}
    }
    assert updated(User.lines[0].parts.add_to_set([3])) == {"$addToSet": {"lines.0.parts": {"$each": [3]}}}
    # The value is encoded as a value, whatever it holds.
    with pytest.raises(InvalidDocumentError):
        User.meta.add_to_set([{"$where": "1"}])
    assert updated(User.meta.add_to_set(["$where"])) == {"$addToSet": {"meta": {"$each": ["$where"]}}}


def test_add_to_set_refuses_what_is_not_a_list_or_a_value_of_its_elements() -> None:
    # One iterable, as append() and a set's add() take: a str or a document is not one.
    with pytest.raises(TypeError, match=r"add_to_set\(\) takes an iterable of values, got str"):
        User.tags.add_to_set("a")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match=r"takes an iterable of values, got dict"):
        User.meta.add_to_set({"a": 1})
    with pytest.raises(TypeError, match=r"use add\(\) and discard\(\) on sets"):
        User.roles.add_to_set(["x"])  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="add_to_set\\(\\) is for lists"):
        User.name.add_to_set(["x"])  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match="tags"):
        User.tags.add_to_set([3])  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="through an array"):
        User.lines.parts.add_to_set([1])  # type: ignore[attr-defined]
    with pytest.raises(TypeError, match="bsonic sets"):
        User.updated.add_to_set([1])  # type: ignore[arg-type]
    compiled = compile_update([User.tags.add_to_set(["a", "b"])], User)
    assert [error.message for _, error in compiled.guards] == ["would have more elements than max_length=5"]
    with pytest.raises(ValidationError, match="exceeds max_length=5"):
        User.tags.add_to_set(list("abcdef"))


def test_set_now_sets_the_servers_time() -> None:
    assert updated(User.seen.set_now()) == {"$currentDate": {"seen": {"$type": "date"}}}
    assert updated(User.created.set_now()) == {"$currentDate": {"created": {"$type": "date"}}}
    assert compile_update([Place.opened.set_now()], Place).update == {"$currentDate": {"opened": {"$type": "date"}}}
    with pytest.raises(TypeError, match="is str: set_now\\(\\) is for datetime fields"):
        User.name.set_now()  # type: ignore[misc]
    with pytest.raises(TypeError, match="is date: set_now\\(\\) is for datetime fields"):
        User.born.set_now()  # type: ignore[misc]
    with pytest.raises(TypeError, match="bsonic sets updated_at on every update"):
        User.updated.set_now()
    with pytest.raises(ValidationError, match="cannot check the server's time against the field's bounds"):
        Place.closes.set_now()
    with pytest.raises(ValueError, match="change the same field"):
        compile_update([User.seen.set_now(), User.seen.set(datetime(2020, 1, 1, tzinfo=UTC))], User)


def test_rename_to_and_rename_from_move_a_value_between_stored_keys() -> None:
    assert updated(User.age.rename_to("years")) == {"$rename": {"age": "years"}}
    assert updated(User.age.rename_from("years")) == {"$rename": {"years": "age"}}
    assert updated(User.name.rename_from("full_name")) == {"$rename": {"full_name": "n"}}  # stored names
    assert updated(User.address.city.rename_from("town")) == {"$rename": {"address.town": "address.city"}}
    assert updated(User.address.city.rename_to("town"), User.age.set(3)) == {
        "$rename": {"address.city": "address.town"},
        "$set": {"age": 3},
    }
    assert updated(User.age.rename_from("years"), User.name.rename_from("full_name")) == {
        "$rename": {"years": "age", "full_name": "n"}
    }
    with pytest.raises(ValueError, match="change the same field"):
        compile_update([User.age.rename_from("years"), User.score.rename_from("years")], User)
    with pytest.raises(ValueError, match="change the same field"):
        compile_update([User.age.rename_from("years"), User.age.set(1)], User)


def test_rename_refuses_keys_that_are_operators_paths_or_other_fields() -> None:
    for bad in ("$where", "a.b", "", "a\0b"):
        with pytest.raises(ValueError, match=r"keys must|key"):
            User.age.rename_to(bad)
        with pytest.raises(ValueError, match=r"keys must|key"):
            User.age.rename_from(bad)
    with pytest.raises(ValueError, match=r"that is the field.s own key"):
        User.age.rename_to("age")
    with pytest.raises(ValueError, match=r"stored name of User\.score"):
        User.age.rename_to("score")
    with pytest.raises(ValueError, match=r"stored name of User\.name"):
        User.age.rename_from("n")
    with pytest.raises(ValueError, match=r"stored name of User\.id"):
        User.age.rename_from("_id")
    with pytest.raises(TypeError, match="the id cannot change"):
        User.id.rename_to("x")
    with pytest.raises(TypeError, match="bsonic sets updated_at"):
        User.updated.rename_to("x")
    with pytest.raises(ValidationError, match="the field is required"):
        User.email.rename_to("mail")
    with pytest.raises(TypeError, match="through an array"):
        User.lines.parts.rename_to("x")  # type: ignore[attr-defined]
    assert updated(User.email.rename_from("mail")) == {"$rename": {"mail": "email"}}


class RenamedTown(bsonic.Document):
    name: Attr[str] = field(default="")


class SecretTown(RenamedTown):
    pin: Attr[str] = field(default="", secret=True)


class RenamedPet(bsonic.Model, collection="unit_renamed_pets", type_attribute="kind"):
    nick: Attr[str]
    town: Attr[RenamedTown | None] = field(default=None)


class RenamedDog(RenamedPet, entity="dog"):
    pass


def test_rename_refuses_the_type_attribute_of_a_polymorphic_model() -> None:
    # Renaming a value into the type attribute would make a document read as another class (or none).
    with pytest.raises(ValueError, match=r"'kind' is the type attribute of RenamedDog's documents"):
        RenamedDog.nick.rename_to("kind")
    with pytest.raises(ValueError, match=r"'kind' is the type attribute of RenamedPet's documents"):
        RenamedPet.nick.rename_from("kind")
    renamed = compile_update([RenamedPet.nick.rename_from("_type")], RenamedPet)  # not this model's
    assert renamed.update == {"$rename": {"_type": "nick"}}


class RenamedAdmin(RenamedPet, entity="admin"):
    token: Attr[str] = field(default="", secret=True, stored_name="tok")


def test_rename_refuses_the_keys_that_subclasses_declare() -> None:
    # An update through the base writes the documents of its subclasses too, where the key is a
    # field (a secret one, say): renaming into it or out of it would move a value it holds.
    with pytest.raises(ValueError, match=r"'tok' is the stored name of RenamedAdmin\.token"):
        RenamedPet.nick.rename_from("tok")
    with pytest.raises(ValueError, match=r"'tok' is the stored name of RenamedAdmin\.token"):
        RenamedPet.nick.rename_to("tok")
    # A sibling's documents are not the subclass's: its updates never write them.
    assert compile_update([RenamedDog.nick.rename_from("tok")], RenamedDog).update == {"$rename": {"tok": "nick"}}
    # An embedded document's field may hold an instance of a subclass, which stores its own fields beside.
    with pytest.raises(ValueError, match=r"'pin' is the stored name of SecretTown\.pin"):
        RenamedPet.town.name.rename_from("pin")
    with pytest.raises(ValueError, match=r"'pin' is the stored name of SecretTown\.pin"):
        RenamedPet.town.name.rename_to("pin")


class Town(bsonic.Document):
    city: Attr[str]
    town: Attr[str] = field(default="")
    note: Attr[str] = field(default="")


class NarrowedTown(Town):
    code: Attr[str] = field(default="")


class NarrowedOwner(bsonic.Model, collection="unit_narrowed_owners"):
    name: Attr[str] = field(default="")


class NarrowedAdmin(NarrowedOwner, entity="admin"):
    level: Attr[int] = field(default=0)


class NarrowedStranger(bsonic.Model, collection="unit_narrowed_strangers"):
    name: Attr[str] = field(default="")


class NarrowedPlace(bsonic.Document):
    city: Attr[str] = field(default="")


class NarrowedStatus(enum.StrEnum):
    OPEN = "open"
    SHUT = "shut"


class NarrowedBase(bsonic.Model, abstract=True):
    status: Attr[str] = field(default="open")
    payload: Attr[Any | None] = field(default=None)
    stamp: Attr[Any | None] = field(default=None)
    either: Attr[date | int] = field(default=0)
    required: Attr[int] = field(default=0)
    mixed: Attr[str] = field(default="")
    letter: Attr[Literal["a", "b"]] = field(default="a")
    place: Attr[Town | None] = field(default=None)
    seen: Attr[datetime | None] = field(default=None, codec=bsonic.EpochMillisCodec())
    owner: Attr[bsonic.Ref[NarrowedOwner] | None] = field(default=None)
    other: Attr[bsonic.Ref[NarrowedOwner] | None] = field(default=None)
    blob: Attr[bytes] = field(default=b"")
    kind: Attr[str] = field(default="a")
    count: Attr[int | None] = field(default=None)
    home: Attr[Town | None] = field(default=None)
    tags: Attr[list[str]] = field(default_factory=list)
    marks: Attr[list[str]] = field(default_factory=list)


class NarrowedPost(NarrowedBase, collection="unit_narrowed_posts"):
    status: Attr[NarrowedStatus] = field(default=NarrowedStatus.OPEN)  # pyrefly: ignore[bad-override]
    payload: Attr[int | None] = field(default=None)  # pyrefly: ignore[bad-override]
    stamp: Attr[datetime | None] = field(default=None, codec=bsonic.EpochMillisCodec())  # pyrefly: ignore[bad-override]
    either: Attr[int] = field(default=0)  # pyrefly: ignore[bad-override]
    required: Attr[int | None] = field(default=None)  # pyrefly: ignore[bad-override]  # (takes None)
    mixed: Attr[str | date] = field(default="")  # pyrefly: ignore[bad-override]  # (takes a date)
    letter: Attr[Literal["c"]] = field(default="c")  # pyrefly: ignore[bad-override]  # (another value)
    place: Attr[NarrowedPlace | None] = field(default=None)  # pyrefly: ignore[bad-override]  # (unrelated)
    seen: Attr[datetime | None] = field(default=None)  # (stored as a date, not by the base's codec)
    owner: Attr[bsonic.Ref[NarrowedAdmin] | None] = field(default=None)  # pyrefly: ignore[bad-override]
    other: Attr[bsonic.Ref[NarrowedStranger] | None] = field(default=None)  # pyrefly: ignore[bad-override]
    blob: Attr[uuid.UUID] = field(default_factory=uuid.uuid4)  # pyrefly: ignore[bad-override]  # (binData too)
    kind: Attr[Literal["a", "b"]] = field(default="a")  # pyrefly: ignore[bad-override]
    count: Attr[int] = field(default=0)  # pyrefly: ignore[bad-override]
    home: Attr[NarrowedTown | None] = field(default=None)  # pyrefly: ignore[bad-override]
    tags: Attr[list[Literal["x", "y"]]] = field(default_factory=list)  # pyrefly: ignore[bad-override]
    marks: Attr[list[int]] = field(default_factory=list)  # pyrefly: ignore[bad-override]  # (of another type)


class NarrowedNote(NarrowedBase, collection="unit_narrowed_notes"):
    kind: Attr[Literal["a"]] = field(default="a")  # pyrefly: ignore[bad-override]


class Resident(bsonic.Model, collection="residents"):
    nick: Attr[str] = field(default="")
    home: Attr[Town | None] = field(default=None)
    homes: Attr[list[Town]] = field(default_factory=list)


def test_renames_look_inside_embedded_documents_and_refuse_array_elements() -> None:
    with pytest.raises(ValueError, match=r"the stored name of Town\.town"):
        Resident.home.city.rename_from("town")
    with pytest.raises(ValueError, match=r"the stored name of Town\.city"):
        Resident.home.note.rename_to("city")
    with pytest.raises(ValidationError, match="the field is required"):
        Resident.home.city.rename_to("x")
    assert compile_update([Resident.home.note.rename_to("remark")], Resident).update == {
        "$rename": {"home.note": "home.remark"}
    }
    for path in (Resident.homes[0].note, Resident.homes.each().note, Resident.homes.where(Town.city == "x").note):
        with pytest.raises(TypeError, match="cannot rename a field of an array element"):
            path.rename_to("remark")
        with pytest.raises(TypeError, match="cannot rename a field of an array element"):
            path.rename_from("remark")


async def test_rename_is_refused_in_an_upsert() -> None:
    from bsonic.testing import memory_client

    async with memory_client() as client:
        with pytest.raises(ValueError, match=r"\$rename of old to nick moves the value of a declared field"):
            await client.model(Resident).update(ObjectId(), Resident.nick.rename_from("old"), upsert=True)
        with pytest.raises(ValueError, match=r"\$rename of nick to legacy moves the value of a declared field"):
            await client.model(Resident).find_one_and_update(
                Resident.nick == "x", Resident.nick.rename_to("legacy"), upsert=True
            )
        # Keys that no field declares conflict with nothing (raw updates did this before).
        id = ObjectId()
        await client.model(Resident).update(id, bsonic.raw_update({"$rename": {"old": "legacy"}}), upsert=True)
        assert await client.model(Resident).get(id) is not None


# ---- text search and geospatial conditions (#146) ---------------------------------------------


class Stop(bsonic.Document):
    name: Attr[str] = field(default="")
    location: Attr[bsonic.geo.Point | None] = field(default=None)


class Venue(bsonic.Model, collection="venues"):
    name: Attr[str]
    location: Attr[bsonic.geo.Point]
    area: Attr[bsonic.geo.Geometry | None] = field(default=None)
    stops: Attr[list[Stop]] = field(default_factory=list)
    rating: Attr[float] = field(default=0.0)
    floor: Attr[float] = field(default=0.0)
    limit: Attr[float | None] = field(default=None)
    opened: Attr[datetime] = field(default_factory=lambda: datetime.now(UTC))

    search = bsonic.Index(bsonic.text("name"))
    nearby = bsonic.Index(bsonic.geosphere("location"))


SQUARE = bsonic.geo.Polygon([(0, 0), (2, 0), (2, 2), (0, 2), (0, 0)])
CENTER = bsonic.geo.Point(10.75, 59.91)


def test_text_search_compiles_to_text_with_its_options() -> None:
    assert bsonic.text_search("coffee -decaf").to_filter() == {"$text": {"$search": "coffee -decaf"}}
    condition = bsonic.text_search('"flat white"', language="fr", case_sensitive=True, diacritic_sensitive=True)
    assert condition.to_filter() == {
        "$text": {"$search": '"flat white"', "$language": "fr", "$caseSensitive": True, "$diacriticSensitive": True}
    }
    assert (bsonic.text_search("x") & (Venue.rating > 3)).to_filter() == {
        "$and": [{"$text": {"$search": "x"}}, {"rating": {"$gt": 3.0}}]
    }
    # The search is a value: what looks like an operator is text to search for.
    assert bsonic.text_search('{"$where": "1"}').to_filter() == {"$text": {"$search": '{"$where": "1"}'}}


@pytest.mark.parametrize(
    ("make", "error", "message"),
    [
        (lambda: bsonic.text_search(3), TypeError, "takes the text as a str, got int"),  # type: ignore[arg-type]
        (lambda: bsonic.text_search("a\0b"), ValueError, "cannot hold NUL"),
        (lambda: bsonic.text_search("a", language="klingon"), ValueError, "must be a language of MongoDB's text"),
        (lambda: bsonic.text_search("a", case_sensitive=1), TypeError, "case_sensitive= takes a bool, got int"),  # type: ignore[arg-type]
    ],
)
def test_text_search_refuses_what_mongodb_would(make: Any, error: type[Exception], message: str) -> None:
    with pytest.raises(error, match=re.escape(message)):
        make()


@pytest.mark.parametrize(
    ("make", "message"),
    [
        (lambda: ~bsonic.text_search("a"), "no bsonic.text_search() under ~"),
        (lambda: bsonic.not_(bsonic.text_search("a") & (Venue.rating > 1)), "no bsonic.text_search() under ~"),
        (lambda: bsonic.text_search("a") & bsonic.text_search("b"), "a query has one bsonic.text_search()"),
        (
            lambda: Venue.stops.elem_match(lambda stop: bsonic.text_search("a")),
            "cannot be inside elem_match(), pull() or where()",
        ),
        (lambda: bsonic.text_search("a") & Venue.location.near(CENTER), "no text_search() and near() in one query"),
        (
            lambda: Venue.location.near(CENTER) | (Venue.rating > 1),
            "within_distance() finds the same documents and goes under |",
        ),
        (lambda: ~Venue.location.near(CENTER), "near() cannot be under ~"),
        (lambda: Venue.location.near(CENTER) & Venue.location.near(CENTER), "a query has one near()"),
        (
            lambda: Venue.stops.elem_match(Stop.location.near(CENTER)),
            "it cannot be inside elem_match(), pull() or where()",
        ),
    ],
)
def test_searches_are_refused_where_mongodb_refuses_them(make: Any, message: str) -> None:
    with pytest.raises(TypeError, match=re.escape(message)):
        compile_filter(make(), Venue)


def test_text_search_in_or_is_left_to_mongodb() -> None:
    # MongoDB takes $text under $or when an index answers every other clause, which depends on the deployment.
    assert (bsonic.text_search("a") | (Venue.id == ObjectId("0" * 24))).to_filter() == {
        "$or": [{"$text": {"$search": "a"}}, {"_id": {"$eq": ObjectId("0" * 24)}}]
    }
    for other in (
        Venue.rating > 1,
        Venue.name != "x",
        Venue.stops.size() > 0,
        (Venue.rating > 1) & (Venue.rating * 2 > 5),  # an index of rating answers the & of both
        ~(Venue.rating > 1),
        Venue.limit < Venue.rating,  # the limit may be None: a guard compares it with null, which an index answers
        Venue.opened < expr.now(),
        ~(Venue.opened == expr.now()),  # 9.0 answers the negation of an equality from an index, 7.0 does not
        ~((Venue.rating > 1) & (Venue.rating < 5)),  # as one range (9.0)
        (Venue.rating > 1) & ~((Venue.rating > 2) | (Venue.rating < 0)),
    ):
        compile_filter(bsonic.text_search("a") | other, Venue)
    compile_filter((bsonic.text_search("a") & (Venue.rating * 2 > 5)) | (Venue.rating > 1), Venue)
    # a raw_filter() is sent as given, whatever its operators
    raw = bsonic.raw_filter({"$expr": {"$gt": ["$rating", "$floor"]}})
    for other in (raw, raw & (Venue.rating * 2 > 5), ~raw):
        compile_filter(bsonic.text_search("a") | other, Venue)
    # without a text search, | takes what no index answers
    compile_filter((Venue.rating * 2 > 5) | (Venue.stops.size() >= 2), Venue)


@pytest.mark.parametrize(
    "other",
    [
        lambda: Venue.rating * 2 > 5,
        lambda: expr.str_len(Venue.name) == 3,
        lambda: Venue.rating == Venue.limit,
        lambda: Venue.rating > Venue.floor,
        lambda: Venue.stops.size() >= 2,
        lambda: Venue.stops.size() == 0,
        lambda: ~(Venue.rating * 2 > 5),
        lambda: (Venue.rating * 2 > 5) & (Venue.stops.size() == 0),
        lambda: (Venue.rating > 1) | (Venue.rating * 2 > 5),
        # != of an expression, and ~ of an expression's comparison other than ==, of an | of several conditions
        # (MongoDB answers the negation of one condition at most), or of one that holds what none answers
        lambda: Venue.opened != expr.now(),
        lambda: Venue.limit != Venue.rating * 2,
        lambda: ~(Venue.opened > expr.now()),
        lambda: ~(Venue.limit < Venue.rating),
        lambda: ~((Venue.rating == 5) | (Venue.rating == 6)),
        lambda: ~((Venue.rating == 5) & (Venue.opened > expr.now())),
        lambda: ~((Venue.rating == 5) & (Venue.stops.size() == 0)),
    ],
)
def test_text_search_in_or_is_refused_beside_what_no_index_answers(other: Any) -> None:
    # MongoDB refuses these with NoQueryExecutionPlans (291) whatever the indexes (checked on 7.0 and 9.0)
    message = "MongoDB takes bsonic.text_search() under | only where an index answers each other condition"
    with pytest.raises(TypeError, match=re.escape(message)):
        compile_filter(bsonic.text_search("a") | other(), Venue)
    with pytest.raises(TypeError, match=re.escape(message)):
        compile_filter(((bsonic.text_search("a") | other()) & (Venue.rating > 1)) | (Venue.rating > 2), Venue)
    with pytest.raises(TypeError, match=re.escape(message)):
        compile_filter(((bsonic.text_search("a") & (Venue.rating > 1)) | other()), Venue)


def test_geo_conditions_compile_to_geojson_operands() -> None:
    point = {"type": "Point", "coordinates": [10.75, 59.91]}
    assert Venue.location.near(CENTER).to_filter() == {"location": {"$near": {"$geometry": point}}}
    assert Venue.location.near(CENTER, min_distance=10, max_distance=500.5).to_filter() == {
        "location": {"$near": {"$geometry": point, "$minDistance": 10.0, "$maxDistance": 500.5}}
    }
    assert Venue.area.within(SQUARE).to_filter() == {"area": {"$geoWithin": {"$geometry": SQUARE.to_geojson()}}}
    within = Venue.location.within_distance(CENTER, 1000).to_filter()
    assert within == {"location": {"$geoWithin": {"$centerSphere": [[10.75, 59.91], 1000 / bsonic.geo.EARTH_RADIUS]}}}
    line = bsonic.geo.LineString([(0, 0), (1, 1)])
    assert Venue.area.intersects(line).to_filter() == {"area": {"$geoIntersects": {"$geometry": line.to_geojson()}}}
    # Inside elem_match(), on fields of embedded documents, and under ~ (within_distance, within, intersects).
    assert Venue.stops.elem_match(Stop.location.within(SQUARE)).to_filter() == {
        "stops": {"$elemMatch": {"location": {"$geoWithin": {"$geometry": SQUARE.to_geojson()}}}}
    }
    assert (~Venue.location.within(SQUARE)).to_filter() == {
        "location": {"$not": {"$geoWithin": {"$geometry": SQUARE.to_geojson()}}}
    }
    assert (Venue.location.near(CENTER) & (Venue.rating > 1)).to_filter() == {
        "$and": [{"location": {"$near": {"$geometry": point}}}, {"rating": {"$gt": 1.0}}]
    }
    assert F("where").near(CENTER).to_filter() == {"where": {"$near": {"$geometry": point}}}


@pytest.mark.parametrize(
    ("make", "error", "message"),
    [
        (lambda: Venue.name.near(CENTER), TypeError, "Venue.name is str: near() is for fields of bsonic.geo values"),  # type: ignore[misc]
        (lambda: Venue.rating.within(SQUARE), TypeError, "within() is for fields of bsonic.geo values"),  # type: ignore[misc]
        (lambda: Venue.location.near((1, 2)), TypeError, "near() takes a geo.Point, got tuple"),  # type: ignore[arg-type]
        (lambda: Venue.location.within(CENTER), TypeError, "takes a geo.Polygon or a geo.MultiPolygon, got Point"),  # type: ignore[arg-type]
        (lambda: Venue.location.intersects({"type": "Point"}), TypeError, "takes a bsonic.geo geometry, got dict"),  # type: ignore[arg-type]
        (lambda: Venue.location.within_distance((1, 2), 5), TypeError, "takes a geo.Point, got tuple"),  # type: ignore[arg-type]
        (lambda: Venue.location.near(CENTER, max_distance=-1), ValueError, "max_distance= is a distance in meters"),
        (lambda: Venue.location.near(CENTER, min_distance=float("inf")), ValueError, "got a number that is not finite"),
        (lambda: Venue.location.near(CENTER, max_distance=True), TypeError, "takes a number of meters, got bool"),
        (lambda: Venue.location.near(CENTER, min_distance=5, max_distance=1), ValueError, "is above max_distance"),
        (lambda: Venue.location.within_distance(CENTER, float("nan")), ValueError, "distance= is a distance"),
        # An int beyond any double (a JSON body may hold one of 400 digits) is refused like an infinite one.
        (lambda: Venue.location.near(CENTER, max_distance=10**400), ValueError, "max_distance= is a distance"),
        (lambda: Venue.location.near(CENTER, min_distance=10**400), ValueError, "too large for a float"),
        (lambda: Venue.location.near(CENTER, max_distance=-(10**400)), ValueError, "0 or more, got an int"),
        (lambda: Venue.location.within_distance(CENTER, 10**400), ValueError, "distance= is a distance"),
        (lambda: Venue.location.within_distance(CENTER, 10**5000), ValueError, "too large for a float"),
    ],
)
def test_geo_conditions_refuse_misuse_when_built(make: Any, error: type[Exception], message: str) -> None:
    with pytest.raises(error, match=re.escape(message)):
        make()


def test_text_score_sorts_best_first() -> None:
    assert repr(bsonic.text_score()) == "bsonic.text_score()"
    assert compile_sort([bsonic.text_score(), Venue.name], Venue) == {
        "_textScore": {"$meta": "textScore"},
        "name": 1,
    }
    with pytest.raises(ValueError, match="text_score\\(\\) is given twice"):
        compile_sort([bsonic.text_score(), bsonic.text_score()], Venue)


# ---- conditions on a subclass's own field, through a query of its base (issue #436, ADR 0061) --------


class ScopedPet(bsonic.Model, collection="unit_scoped_pets", type_attribute="kind"):
    name: Attr[str]


class ScopedMammal(ScopedPet, entity="mammal"):
    legs: Attr[int] = field(default=4)


class ScopedDog(ScopedMammal, entity="dog"):
    toy: Attr[int] = field(default=0)
    tags: Attr[list[str]] = field(default_factory=list)


class ScopedCat(ScopedMammal, entity="cat"):
    toy: Attr[str] = field(default="")


class ScopedFish(ScopedPet, entity="fish"):
    name: Attr[Literal["nemo", "dory"]]  # type: ignore[bad-override]  # another type: the field of fish


DOGS = {"kind": {"$in": ["dog"]}}
CATS = {"kind": {"$in": ["cat"]}}


def test_a_condition_on_a_subclass_field_is_scoped_to_its_entities_where_it_stands() -> None:
    def scoped(condition: bsonic.Condition, model: type = ScopedPet) -> Any:
        return plain(compile_filter(condition, model))

    assert scoped(ScopedDog.toy == 1) == {"toy": {"$eq": 1}, **DOGS}
    assert scoped(ScopedDog.toy != 1) == {"toy": {"$ne": 1}, **DOGS}
    assert scoped(~(ScopedDog.toy == 1)) == {"$nor": [{"toy": {"$eq": 1}, **DOGS}]}
    assert scoped((ScopedDog.toy == 1) | (ScopedCat.toy == "x")) == {
        "$or": [{"toy": {"$eq": 1}, **DOGS}, {"toy": {"$eq": "x"}, **CATS}]
    }
    assert scoped((ScopedDog.toy == 1) & (ScopedPet.name == "a")) == {
        "$and": [{"toy": {"$eq": 1}, **DOGS}, {"name": {"$eq": "a"}}]
    }
    assert scoped(ScopedDog.tags.contains("a")) == {"tags": {"$eq": "a"}, **DOGS}
    assert scoped(ScopedDog.tags.elem_match(lambda tag: tag == "a")) == {"tags": {"$elemMatch": {"$eq": "a"}}, **DOGS}
    assert scoped(ScopedDog.tags.size() >= 2) == {"tags.1": {"$exists": True}, **DOGS}
    assert scoped(ScopedDog.tags.size() <= 2) == {"tags": {"$type": "array"}, "tags.2": {"$exists": False}, **DOGS}
    assert scoped(ScopedDog.toy > ScopedDog.legs) == {"$expr": {"$gt": ["$toy", "$legs"]}, **DOGS}
    # The field of an intermediate class: its entities and its subclasses'.
    assert scoped(ScopedDog.legs == 4) == {"legs": {"$eq": 4}, "kind": {"$in": ["cat", "dog", "mammal"]}}
    assert scoped(ScopedDog.legs == 4, ScopedMammal) == {"legs": {"$eq": 4}}
    assert scoped(ScopedDog.toy == 1, ScopedMammal) == {"toy": {"$eq": 1}, **DOGS}
    # A field of the base, inherited: every entity's. Declared again with another type: the subclass's.
    assert scoped(ScopedDog.name == "a") == {"name": {"$eq": "a"}}
    assert scoped(ScopedFish.name == "nemo") == {"name": {"$eq": "nemo"}, "kind": {"$in": ["fish"]}}
    # The subclass's own query, a filter of no model, and models without subclasses: as before.
    assert scoped(ScopedDog.toy == 1, ScopedDog) == {"toy": {"$eq": 1}}
    assert (ScopedDog.toy == 1).to_filter() == {"toy": {"$eq": 1}}
    assert scoped(ScopedPet.name == "a") == {"name": {"$eq": "a"}}
    # A condition on the type attribute itself keeps both.
    assert scoped(F("kind") == "dog") == {"kind": {"$eq": "dog"}}


def test_the_scope_of_a_subclass_field_takes_subclasses_created_later() -> None:
    assert plain(compile_filter(ScopedCat.toy == "x", ScopedPet)) == {"toy": {"$eq": "x"}, **CATS}

    class ScopedKitten(ScopedCat, entity="kitten"):
        pass

    assert plain(compile_filter(ScopedCat.toy == "x", ScopedPet)) == {
        "toy": {"$eq": "x"},
        "kind": {"$in": ["cat", "kitten"]},
    }
    assert plain(compile_filter(ScopedKitten.toy == "x", ScopedPet)) == {
        "toy": {"$eq": "x"},
        "kind": {"$in": ["cat", "kitten"]},
    }


class UnscopedUser(bsonic.Model, collection="unit_unscoped_users"):
    name: Attr[str]


class UnscopedAdmin(UnscopedUser):  # no entity=: its documents carry no type attribute
    perms: Attr[int] = field(default=0)


def test_a_subclass_without_entities_is_not_scoped() -> None:
    assert plain(compile_filter(UnscopedAdmin.perms == 1, UnscopedUser)) == {"perms": {"$eq": 1}}


def test_a_refused_distance_is_never_quoted() -> None:
    for meters, said in ((-7.25, "a negative number"), (float("nan"), "a number that is not finite")):
        with pytest.raises(ValueError, match=f"max_distance= is a distance in meters, 0 or more, got {said}$"):
            Venue.location.near(CENTER, max_distance=meters)
