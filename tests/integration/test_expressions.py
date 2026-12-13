"""Typed paths on a real server: what the filters, sorts and updates they compile to match and change."""

from __future__ import annotations

import enum
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

import pytest

import bsonic
from bsonic import Attr, F, ObjectId, field
from bsonic.expressions import compile_filter, compile_sort, compile_update


class Color(enum.StrEnum):
    RED = "red"
    BLUE = "blue"


class Line(bsonic.Document):
    sku: Attr[str]
    qty: Attr[int] = field(default=1, ge=0)
    parts: Attr[list[int]] = field(default_factory=list)


class Item(bsonic.Model, collection="items"):
    name: Attr[str]
    age: Attr[int | None] = field(default=None, ge=0, le=150)
    born: Attr[date | None] = field(default=None)
    session: Attr[timedelta] = field(default=timedelta(0))
    balance: Attr[Decimal] = field(default=Decimal(0))
    color: Attr[Color] = field(default=Color.RED)
    tags: Attr[list[str]] = field(default_factory=list, max_length=4)
    roles: Attr[set[str]] = field(default_factory=set)
    lines: Attr[list[Line]] = field(default_factory=list, max_length=3)
    labels: Attr[dict[str, int]] = field(default_factory=dict)
    grid: Attr[list[list[int] | None]] = field(default_factory=list)
    seen: Attr[datetime | None] = field(default=None)


async def store(collection: bsonic.Collection, *items: Item | dict[str, Any]) -> None:
    await collection.insert_many([item.to_document() if isinstance(item, Item) else item for item in items])


async def names(collection: bsonic.Collection, condition: bsonic.Condition) -> list[str]:
    return sorted([document["name"] async for document in collection.find(compile_filter(condition, Item))])


async def apply(collection: bsonic.Collection, name: str, *actions: bsonic.UpdateAction) -> dict[str, Any]:
    compiled = compile_update(actions, Item)
    result = await collection.update_one({"name": name}, compiled.update, array_filters=compiled.array_filters or None)
    assert result.modified_count == 1
    document = await collection.find_one({"name": name})
    assert document is not None
    return document


def raw(name: str, **fields: Any) -> dict[str, Any]:
    return {"_id": ObjectId(), "name": name, **fields}


# ---- filters ---------------------------------------------------------------------------------


async def test_filters_compare_values_as_fields_store_them(collection: bsonic.Collection) -> None:
    await store(
        collection,
        Item(
            name="a",
            age=30,
            born=date(1990, 1, 2),
            session=timedelta(minutes=1),
            balance=Decimal("1.50"),
            color=Color.BLUE,
        ),
        Item(name="b", age=None),
        raw("c"),  # no age at all
        Item(name="d", age=45, session=timedelta(seconds=30)),
    )
    assert await names(collection, Item.age > 30) == ["d"]
    assert await names(collection, Item.age == None) == ["b", "c"]  # noqa: E711 - the path builds a condition
    assert await names(collection, Item.age != None) == ["a", "d"]  # noqa: E711
    assert await names(collection, Item.age.between(40, 50)) == ["d"]
    assert await names(collection, Item.born == date(1990, 1, 2)) == ["a"]
    assert await names(collection, Item.session > timedelta(seconds=45)) == ["a"]
    assert await names(collection, Item.balance >= Decimal("1.5")) == ["a"]
    assert await names(collection, Item.balance >= 1) == ["a"]
    assert await names(collection, Item.color == Color.BLUE) == ["a"]
    assert await names(collection, Item.age.is_in([30, None])) == ["a", "b", "c"]
    assert await names(collection, Item.age.not_in([30, None])) == ["d"]
    assert await names(collection, Item.age.exists()) == ["a", "b", "d"]
    assert await names(collection, Item.age.not_exists()) == ["c"]


async def test_conditions_combine(collection: bsonic.Collection) -> None:
    await store(collection, Item(name="a", age=30), Item(name="b", age=None), raw("c"), Item(name="d", age=45))
    assert await names(collection, ~(Item.age > 40)) == ["a", "b", "c"]  # $not matches what has no age
    assert await names(collection, (Item.age > 40) | (Item.name == "c")) == ["c", "d"]
    assert await names(collection, ~((Item.age > 40) | (Item.name == "c"))) == ["a", "b"]
    assert await names(collection, ~((Item.age > 20) & (Item.age < 40))) == ["b", "c", "d"]
    assert await names(collection, (Item.age >= 30) & (Item.age < 40)) == ["a"]
    assert await names(collection, bsonic.raw_filter({"age": {"$mod": [15, 0]}}) & (Item.name != "d")) == ["a"]


async def test_or_of_no_conditions_matches_nothing_wherever_a_condition_goes(collection: bsonic.Collection) -> None:
    # A filter layer's or_() of a list that is empty (#620): no document, and ~ of it every one.
    await store(collection, Item(name="a", age=30, lines=[Line(sku="x", qty=1)]), raw("b"), {"_id": 7, "name": "c"})
    nothing = bsonic.or_()
    assert await names(collection, nothing) == []
    assert await names(collection, ~nothing) == ["a", "b", "c"]
    assert await names(collection, (Item.age == 30) | nothing) == ["a"]
    assert await names(collection, (Item.age == 30) | ~nothing) == ["a", "b", "c"]
    assert await names(collection, Item.lines.elem_match(nothing)) == []
    assert await names(collection, Item.lines.elem_match(~nothing)) == ["a"]
    assert await collection.count_documents(compile_filter(nothing, Item)) == 0
    pipeline = [{"$match": compile_filter(nothing, Item)}]
    assert await collection.aggregate(pipeline).to_list() == []
    # Updates and deletes of it touch nothing, and a $pull of it pulls no element.
    update = compile_update([Item.age.set(1)], Item).update
    assert (await collection.update_many(compile_filter(nothing, Item), update)).modified_count == 0
    pull = compile_update([Item.lines.pull(nothing)], Item).update
    assert (await collection.update_many({}, pull)).modified_count == 0
    # In an array filter (where()), it matches no element; ~ of it, every one.
    none = compile_update([Item.lines.where(nothing).qty.set(5)], Item)
    assert (
        await collection.update_many({"name": "a"}, none.update, array_filters=none.array_filters)
    ).modified_count == 0
    every = compile_update([Item.lines.where(~nothing).qty.set(5)], Item)
    assert (
        await collection.update_many({"name": "a"}, every.update, array_filters=every.array_filters)
    ).modified_count == 1
    assert [line["qty"] async for document in collection.find({"name": "a"}) for line in document["lines"]] == [5]
    assert (await collection.delete_many(compile_filter(nothing, Item))).deleted_count == 0
    assert await collection.count_documents({}) == 3


async def test_or_of_no_conditions_matches_no_element_of_an_array_of_values(collection: bsonic.Collection) -> None:
    # The element itself, not a field of it: ~ of it matches every element, of values as of documents.
    await store(collection, Item(name="a", tags=["x", "y"]), Item(name="b", tags=[]), raw("c"))
    nothing = bsonic.or_()
    assert await names(collection, Item.tags.elem_match(nothing)) == []
    assert await names(collection, Item.tags.elem_match(~nothing)) == ["a"]
    assert await names(collection, Item.tags.elem_match(lambda tag: tag > "x", ~nothing)) == ["a"]
    assert await names(collection, Item.tags.elem_match(lambda tag: tag > "x", nothing)) == []
    keep = compile_update([Item.tags.pull(lambda tag: nothing)], Item).update
    assert (await collection.update_many({"name": "a"}, keep)).modified_count == 0
    every = compile_update([Item.tags.pull(lambda tag: ~nothing)], Item).update
    assert (await collection.update_many({"name": "a"}, every)).modified_count == 1
    assert [document["tags"] async for document in collection.find({"name": "a"})] == [[]]
    none = compile_update([Item.tags.where(lambda tag: nothing).set("z")], Item)
    assert (
        await collection.update_many({"name": "b"}, none.update, array_filters=none.array_filters)
    ).modified_count == 0


async def test_a_query_of_or_of_no_conditions_finds_counts_and_deletes_nothing(models: bsonic.Client) -> None:
    for name, age in (("a", 30), ("b", None)):
        await Item.create(models, name=name, age=age)
    visible: list[str] = []  # the names a user may see: none
    nothing = bsonic.or_(*(Item.name == name for name in visible))
    assert await Item.find(models, nothing).all() == []
    assert await Item.find(models, nothing).count() == 0
    assert await Item.find(models, Item.age == 30, nothing).count() == 0
    assert await Item.find_one(models, nothing) is None
    assert await Item.find(models, nothing).delete() == 0
    assert await Item.find(models, ~nothing).count() == 2


async def test_text_patterns_match_their_text_literally(collection: bsonic.Collection) -> None:
    stored = ["a.b", "axb", "A.B", "(1)x", "x(1)", "end", "end\n", "back\\slash", "x+y"]
    await store(collection, *(Item(name=name) for name in stored))
    assert await names(collection, Item.name.starts_with("a.b")) == ["a.b"]
    assert await names(collection, Item.name.starts_with("a.b", ignore_case=True)) == ["A.B", "a.b"]
    assert await names(collection, Item.name.ends_with("end")) == ["end"]  # \z: not before a final newline
    assert await names(collection, Item.name.contains_text("(1)")) == ["(1)x", "x(1)"]
    assert await names(collection, Item.name.contains_text("\\")) == ["back\\slash"]
    assert await names(collection, Item.name.contains_text("+")) == ["x+y"]
    assert await names(collection, Item.name.regex("^a.b$")) == ["a.b", "axb"]
    assert await names(collection, Item.name.regex("^A", ignore_case=True)) == ["A.B", "a.b", "axb"]


async def test_sets_compare_in_any_order(collection: bsonic.Collection) -> None:
    await store(
        collection,
        raw("ab", roles=["a", "b"]),
        raw("ba", roles=["b", "a"]),
        raw("abc", roles=["a", "b", "c"]),
        raw("a", roles=["a"]),
        raw("none", roles=[]),
    )
    assert await names(collection, Item.roles == {"b", "a"}) == ["ab", "ba"]
    assert await names(collection, Item.roles != {"a", "b"}) == ["a", "abc", "none"]
    assert await names(collection, Item.roles == set()) == ["none"]
    assert await names(collection, Item.roles.contains("c")) == ["abc"]


class Samples(bsonic.Model, collection="samples"):
    values: Attr[set[float]] = field(default_factory=set)


async def test_a_set_equals_itself_with_several_nans(models: bsonic.Client) -> None:
    # Python's NaNs are never equal, so a set holds each; MongoDB's are, and the stored array keeps
    # every one: the condition counts the elements the field stores (#203).
    nans = {float("nan"), float("nan"), 1.5}
    samples = await Samples.create(models, values=nans)
    assert len((await models.model(Samples).get_or_raise(samples.id)).values) == 3
    assert await Samples.find(models, Samples.values == nans).count() == 1
    assert await Samples.find(models, Samples.values == {float("nan"), 1.5}).count() == 0


async def test_array_conditions(collection: bsonic.Collection) -> None:
    await store(
        collection,
        *(
            Item(
                name=f"t{count}",
                tags=[f"x{index}" for index in range(count)],
                lines=[Line(sku=f"s{index}", qty=index, parts=list(range(index))) for index in range(count)],
            )
            for count in range(4)
        ),
    )
    assert await names(collection, Item.tags.contains("x1")) == ["t2", "t3"]
    assert await names(collection, Item.tags.contains_all(["x0", "x2"])) == ["t3"]
    assert await names(collection, Item.tags.contains_any(["x2", "zz"])) == ["t3"]
    assert await names(collection, Item.tags[1] == "x1") == ["t2", "t3"]
    assert await names(collection, Item.tags.elem_match(lambda tag: (tag > "x0") & (tag < "x2"))) == ["t2", "t3"]
    assert await names(collection, Item.lines.sku == "s1") == ["t2", "t3"]
    assert await names(collection, Item.lines[0].qty == 0) == ["t1", "t2", "t3"]
    assert await names(collection, Item.lines.elem_match(Line.sku == "s2", Line.qty == 2)) == ["t3"]
    assert await names(collection, Item.lines.elem_match(Line.sku == "s2", Line.qty == 1)) == []
    assert await names(collection, (Item.lines.sku == "s2") & (Item.lines.qty == 1)) == ["t3"]  # any elements
    assert await names(collection, Item.lines.elem_match(Line.parts.contains(1))) == ["t3"]
    assert await names(collection, Item.lines.parts.size() > 1) == ["t3"]


async def test_sizes(collection: bsonic.Collection) -> None:
    await store(
        collection,
        *(Item(name=f"t{count}", tags=["x"] * count, lines=[Line(sku="s")] * count) for count in range(4)),
        raw("missing"),
        # A string, and an element with a key "5", which a path lines.5 would match too.
        raw("odd", tags="text", lines=[{"5": 1}]),
    )
    assert await names(collection, Item.tags.size() == 2) == ["t2"]
    assert await names(collection, Item.tags.size() != 2) == ["missing", "odd", "t0", "t1", "t3"]
    assert await names(collection, Item.tags.size() > 1) == ["t2", "t3"]
    assert await names(collection, Item.tags.size() >= 0) == ["t0", "t1", "t2", "t3"]
    assert await names(collection, Item.tags.size() < 2) == ["t0", "t1"]
    assert await names(collection, Item.tags.size() <= 0) == ["t0"]
    assert await names(collection, Item.tags.size().between(1, 2)) == ["t1", "t2"]
    assert await names(collection, ~(Item.tags.size() > 1)) == ["missing", "odd", "t0", "t1"]
    assert await names(collection, Item.lines.size() > 0) == ["odd", "t1", "t2", "t3"]
    assert await names(collection, ~(Item.lines.size() > 0)) == ["missing", "t0"]
    assert await names(collection, Item.lines.size() > 1) == ["t2", "t3"]
    assert await names(collection, Item.lines.size() > 5) == []
    assert await names(collection, Item.lines.size() <= 1) == ["odd", "t0", "t1"]
    assert await names(collection, ~(Item.lines.size() <= 1)) == ["missing", "t2", "t3"]
    assert await names(collection, Item.lines.size().between(1, 2)) == ["odd", "t1", "t2"]


async def test_sizes_of_nested_arrays(collection: bsonic.Collection) -> None:
    await store(
        collection,
        Item(name="short", grid=[[5]]),
        Item(name="long", grid=[[5, 6]]),
        Item(name="empty", grid=[[]]),
        Item(name="none", grid=[None]),
    )
    assert await names(collection, Item.grid.elem_match(lambda row: row.size() <= 1)) == ["empty", "short"]
    assert await names(collection, Item.grid.elem_match(lambda row: row.size() > 1)) == ["long"]
    assert await names(collection, Item.grid.elem_match(lambda row: row.size().between(1, 2))) == ["long", "short"]
    assert await names(collection, Item.grid.elem_match(lambda row: ~(row.size() <= 1))) == ["long"]

    compiled = compile_update([Item.grid.where(lambda row: row.size() < 2).set([0])], Item)
    await collection.update_many({}, compiled.update, array_filters=compiled.array_filters)
    grids = {document["name"]: document["grid"] async for document in collection.find({})}
    assert grids == {"short": [[0]], "long": [[5, 6]], "empty": [[0]], "none": [None]}

    for action in (Item.grid.pull(lambda row: row.contains(6)), Item.grid.pull(lambda row: row.size() == 1)):
        await collection.update_many({}, compile_update([action], Item).update)
    grids = {document["name"]: document["grid"] async for document in collection.find({})}
    assert grids == {"short": [], "long": [], "empty": [], "none": [None]}


async def test_dict_values_and_free_paths(collection: bsonic.Collection) -> None:
    await store(
        collection,
        Item(name="a", labels={"x": 1, "y": 5}),
        Item(name="b", labels={"x": 3}),
        raw("c", legacy={"code": 7}),
    )
    assert await names(collection, Item.labels["x"] >= 2) == ["b"]
    assert await names(collection, Item.labels["y"].exists()) == ["a"]
    assert await names(collection, F("legacy.code") == 7) == ["c"]


async def test_sorts(collection: bsonic.Collection) -> None:
    await store(collection, Item(name="a", age=3), Item(name="b", age=1), Item(name="c", age=3), Item(name="d"))
    sort = compile_sort([Item.age.desc(), Item.name.asc()], Item)
    assert [document["name"] async for document in collection.find({}, sort=sort)] == ["a", "c", "b", "d"]


# ---- updates ---------------------------------------------------------------------------------


async def test_update_actions(collection: bsonic.Collection) -> None:
    await store(
        collection,
        Item(
            name="a",
            age=30,
            session=timedelta(minutes=1),
            balance=Decimal("2.50"),
            tags=["x", "y"],
            roles={"r1"},
            labels={"k": 1},
            lines=[Line(sku="s0", qty=2), Line(sku="s1", qty=0)],
        ),
    )
    document = await apply(
        collection,
        "a",
        Item.age.increment(5),
        Item.session.increment(timedelta(seconds=30)),
        Item.balance.decrement(Decimal("0.75")),
        Item.tags.append(["z"]),
        Item.roles.add({"r2", "r1"}),
        Item.labels["k"].increment(2),
        Item.labels["new"].set(7),
        Item.lines.pull(Line.qty == 0),
        Item.born.set(date(2000, 1, 1)),
        Item.color.set(Color.BLUE),
    )
    item = Item.from_document(document)
    assert (item.age, item.session, item.balance) == (35, timedelta(seconds=90), Decimal("1.75"))
    assert (item.tags, item.roles, item.labels) == (["x", "y", "z"], {"r1", "r2"}, {"k": 3, "new": 7})
    assert [line.sku for line in item.lines] == ["s0"]
    assert document["born"] == datetime(2000, 1, 1, tzinfo=UTC)
    assert document["color"] == "blue"

    document = await apply(
        collection,
        "a",
        Item.balance.mul(2),
        Item.tags.prepend(["w"]),
        Item.roles.discard({"r1"}),
        Item.lines.push(Line(sku="s9", qty=9), Line(sku="s5", qty=5), sort=Line.qty.desc(), slice=2),
        Item.labels["k"].remove(),
    )
    item = Item.from_document(document)
    assert (item.balance, item.tags, item.roles) == (Decimal("3.50"), ["w", "x", "y", "z"], {"r2"})
    assert item.labels == {"new": 7}
    assert [line.sku for line in item.lines] == ["s9", "s5"]

    document = await apply(collection, "a", Item.tags.pop_first(), Item.lines.pop_last(), Item.age.min(30))
    item = Item.from_document(document)
    assert (item.tags, [line.sku for line in item.lines], item.age) == (["x", "y", "z"], ["s9"], 30)

    document = await apply(collection, "a", Item.age.remove(), Item.balance.max(Decimal(4)))
    assert "age" not in document
    assert Item.from_document(document).balance == Decimal(4)


async def test_push_sorts_by_paths_of_the_elements(collection: bsonic.Collection) -> None:
    await store(collection, Item(name="a", lines=[Line(sku="b", qty=2)]))
    document = await apply(collection, "a", Item.lines.push(Line(sku="c", qty=1), sort=Line.sku))
    assert [line["sku"] for line in document["lines"]] == ["b", "c"]
    document = await apply(collection, "a", Item.lines.push(Line(sku="a", qty=3), sort=Line.qty))
    assert [line["sku"] for line in document["lines"]] == ["c", "b", "a"]


async def test_pull_removes_equal_elements_only(collection: bsonic.Collection) -> None:
    await store(collection, Item(name="a", tags=["x", "y", "x"], lines=[Line(sku="x", qty=1), Line(sku="x", qty=2)]))
    document = await apply(collection, "a", Item.tags.pull("x"), Item.lines.pull(Line(sku="x", qty=1)))
    assert document["tags"] == ["y"]
    assert [line["qty"] for line in document["lines"]] == [2]  # a document is not a query of its fields here
    document = await apply(collection, "a", Item.tags.pull(lambda tag: tag.starts_with("y")))
    assert document["tags"] == []


async def test_pull_of_a_negated_condition_on_values_removes_what_it_does_not_match(
    collection: bsonic.Collection,
) -> None:
    # Servers refuse a $pull condition on the elements themselves that starts with $not (#639).
    await store(collection, Item(name="a", tags=["x", "y", "b"]), Item(name="b", grid=[[1], [1, 2], None]))
    document = await apply(collection, "a", Item.tags.pull(lambda tag: ~(tag == "x")))
    assert document["tags"] == ["x"]
    await apply(collection, "a", Item.tags.set(["x", "y", "b"]))
    document = await apply(collection, "a", Item.tags.pull(lambda tag: ~tag.starts_with("x") & (tag > "a")))
    assert document["tags"] == ["x"]
    await apply(collection, "a", Item.tags.set(["x", "y", "b"]))
    document = await apply(collection, "a", Item.tags.pull(lambda tag: (tag > "a") & ~tag.is_in(["y"])))
    assert document["tags"] == ["y"]
    document = await apply(collection, "b", Item.grid.pull(lambda row: ~(row.size() == 1)))
    assert document["grid"] == [[1]]


async def test_positional_updates(collection: bsonic.Collection) -> None:
    await store(
        collection,
        Item(
            name="a",
            tags=["a", "b"],
            lines=[Line(sku="x", qty=1, parts=[1, 5]), Line(sku="y", qty=2, parts=[7]), Line(sku="x", qty=3)],
        ),
    )
    lines = Item.lines.where(Line.sku == "x")
    document = await apply(collection, "a", lines.qty.increment(10), lines.parts.append([9]))
    assert [(line["qty"], line["parts"]) for line in document["lines"]] == [(11, [1, 5, 9]), (2, [7]), (13, [9])]
    document = await apply(collection, "a", Item.lines.each().parts.where(lambda part: part >= 5).set(0))
    assert [line["parts"] for line in document["lines"]] == [[1, 0, 0], [0], [0]]
    eleven = Item.lines.where(lambda line: (line.qty > 10) & (line.qty < 12))
    document = await apply(collection, "a", eleven.sku.set("q"))
    assert [line["sku"] for line in document["lines"]] == ["q", "y", "x"]
    document = await apply(collection, "a", Item.tags[1].set("z"), Item.lines[1].qty.set(0))
    assert document["tags"] == ["a", "z"]
    assert [line["qty"] for line in document["lines"]] == [11, 0, 13]


async def test_set_on_insert_writes_only_new_documents(collection: bsonic.Collection) -> None:
    for age, color in ((3, Color.BLUE), (4, Color.RED)):
        compiled = compile_update([Item.age.set(age), Item.color.set_on_insert(color)], Item)
        await collection.update_one({"name": "new"}, compiled.update, upsert=True)
    document = await collection.find_one({"name": "new"})
    assert document is not None
    assert (document["age"], document["color"]) == (4, "blue")


async def test_raw_updates(collection: bsonic.Collection) -> None:
    await store(collection, Item(name="a"))
    document = await apply(collection, "a", bsonic.raw_update({"$currentDate": {"seen": True}}), Item.age.set(1))
    assert isinstance(document["seen"], datetime)
    assert document["age"] == 1


async def test_guards_hold_bounds_on_the_server(collection: bsonic.Collection) -> None:
    await store(
        collection,
        Item(name="young", age=100),
        Item(name="old", age=145),
        Item(name="full", tags=["a", "b", "c", "d"], lines=[Line(sku="s")] * 3),
        Item(name="room", tags=["a"], lines=[Line(sku="s")] * 2),
    )
    ((condition, error),) = compile_update([Item.age.increment(10)], Item).guards
    assert await names(collection, condition) == ["young"]
    assert (error.path, error.message) == ("age", "would be above its bound le=150")
    ((condition, _),) = compile_update([Item.tags.append(["e"])], Item).guards
    assert await names(collection, condition) == ["old", "room", "young"]
    ((condition, _),) = compile_update([Item.lines.append([Line(sku="t")])], Item).guards  # counted by $expr
    assert await names(collection, condition) == ["old", "room", "young"]
    compiled = compile_update([Item.lines.append([Line(sku="t")])], Item)
    guarded = compile_filter((Item.name == "full") & compiled.guards[0][0], Item)
    assert (await collection.update_one(guarded, compiled.update)).matched_count == 0


async def test_add_to_set_adds_each_value_a_list_lacks(collection: bsonic.Collection) -> None:
    await store(collection, raw("a", tags=["x"], lines=[]))
    document = await apply(collection, "a", Item.tags.add_to_set(["x", "y", "y"]))
    assert document["tags"] == ["x", "y"]
    document = await apply(collection, "a", Item.tags.add_to_set(["z"]), Item.lines.add_to_set([Line(sku="s")]))
    assert document["tags"] == ["x", "y", "z"]
    assert [line["sku"] for line in document["lines"]] == ["s"]
    # A value that looks like an operator is stored as a value.
    document = await apply(collection, "a", Item.tags.add_to_set(["$where"]))
    assert document["tags"][-1] == "$where"


async def test_set_now_stores_the_servers_time_in_milliseconds(collection: bsonic.Collection) -> None:
    await store(collection, raw("a"))
    before = datetime.now(UTC) - timedelta(minutes=5)
    document = await apply(collection, "a", Item.seen.set_now())
    seen = document["seen"]
    assert isinstance(seen, datetime)
    assert before < seen.replace(tzinfo=seen.tzinfo or UTC) < before + timedelta(minutes=10)
    assert seen.microsecond % 1000 == 0


async def test_rename_moves_a_value_between_stored_keys(collection: bsonic.Collection) -> None:
    await store(collection, raw("a", legacy=7, age=1), raw("b", age=2))
    document = await apply(collection, "a", Item.age.rename_from("legacy"))
    assert document["age"] == 7
    assert "legacy" not in document
    document = await apply(collection, "a", Item.age.rename_to("years"))
    assert document["years"] == 7
    assert "age" not in document
    # A document without the key is left alone.
    compiled = compile_update([Item.age.rename_from("legacy")], Item)
    result = await collection.update_one({"name": "b"}, compiled.update)
    assert result.matched_count == 1
    assert result.modified_count == 0
    assert (await collection.find_one({"name": "b"}))["age"] == 2  # type: ignore[index]


class Card(bsonic.Document):
    kind: Attr[Literal["card"]] = field(default="card")
    last4: Attr[str] = field(default="0000")


class Invoice(bsonic.Document):
    kind: Attr[Literal["invoice"]] = field(default="invoice")
    number: Attr[int] = field(default=0, ge=0)


class Wallet(bsonic.Model, collection="wallets"):
    payment: Attr[Card | Invoice | None] = field(default=None, discriminator="kind")
    payments: Attr[list[Card | Invoice]] = field(default_factory=list)


async def test_a_part_of_one_member_of_a_union_changes_in_documents_that_hold_it(models: bsonic.Client) -> None:
    repository = models.model(Wallet)
    collection = models.collection("wallets")
    card = await Wallet.create(models, payment=Card(), payments=[Card(), Invoice(), Card(last4="1111")])
    invoice = await Wallet.create(models, payment=Invoice())
    before = await collection.find_one({"_id": invoice.id})
    with pytest.raises(
        bsonic.ValidationError,
        match=r"^Wallet\.payment\.last4: the document's payment is an Invoice \(by its kind\), and last4 is a field "
        r"of Card: set Wallet\.payment whole, to a Card",
    ):
        await repository.update(invoice, Wallet.payment.last4.set("1234"))
    result = await repository.update_many(Wallet.id.is_in([card.id, invoice.id]), Wallet.payment.last4.set("4321"))
    assert result.modified_count == 1
    assert await collection.find_one({"_id": invoice.id}) == before
    # The member explains the refusal before the action's own guards (a bound), and a document
    # without the union says that.
    with pytest.raises(bsonic.ValidationError, match=r"^Wallet\.payment\.number: the document's payment is a Card"):
        await repository.update(card, Wallet.payment.number.decrement(1))
    empty = await Wallet.create(models)
    with pytest.raises(bsonic.ValidationError, match=r"payment\.last4: the document that holds the field is missing"):
        await repository.update(empty, Wallet.payment.last4.set("1"))
    card = await repository.update(card, Wallet.payments.each().last4.set("2222"), Wallet.payment.last4.set("1"))
    assert card.payment == Card(last4="1")
    assert card.payments == [Card(last4="2222"), Invoice(), Card(last4="2222")]
    card = await repository.update(card, Wallet.payments.where(Invoice.number == 0).number.increment())
    assert card.payments == [Card(last4="2222"), Invoice(number=1), Card(last4="2222")]
    with pytest.raises(bsonic.ValidationError, match=r"payments\[0\]\.number: the document's payments\[0\] is a Card"):
        await repository.update(card, Wallet.payments[0].number.set(3))
    stored = await collection.find_one({"_id": card.id})
    assert stored is not None
    assert [sorted(payment) for payment in stored["payments"]] == [
        ["kind", "last4"],
        ["kind", "number"],
        ["kind", "last4"],
    ]
