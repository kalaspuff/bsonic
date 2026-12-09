"""Aggregations of models: the pipelines they compile and what they refuse, before any request."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

import bsonic
from bsonic import Attr, F, field

URI = "mongodb://127.0.0.1:9/app"  # nothing listens: every test here fails if it sends a request


class Address(bsonic.Document):
    city: Attr[str]
    zip: Attr[str] = field(default="")


class User(bsonic.Model, collection="users"):
    email: Attr[str]
    name: Attr[str] = field(default="", read_names=("full_name",))
    age: Attr[int | None] = field(default=None, ge=0)
    score: Attr[float] = field(default=0.0)
    balance: Attr[Decimal] = field(default=Decimal(0))
    online: Attr[timedelta] = field(default=timedelta(0))
    active: Attr[bool] = field(default=True)
    tags: Attr[list[str]] = field(default_factory=list)
    address: Attr[Address | None] = field(default=None)
    labels: Attr[dict[str, int]] = field(default_factory=dict)
    created_at: Attr[datetime] = bsonic.created_at()

    by_age = bsonic.Index("age")


class Part(bsonic.Document):
    qty: Attr[int] = field(default=1)


class Line(bsonic.Document):
    sku: Attr[str]
    qty: Attr[int] = field(default=1)
    parts: Attr[list[Part]] = field(default_factory=list)


class Order(bsonic.Model, collection="orders"):
    customer_id: Attr[bsonic.ObjectId]
    total: Attr[float]
    lines: Attr[list[Line]] = field(default_factory=list)


class Elsewhere(bsonic.Model, collection="notes", database="other"):
    title: Attr[str]


class Animal(bsonic.Model, collection="animals"):
    name: Attr[str]
    owner_id: Attr[bsonic.ObjectId | None] = field(default=None)


class Dog(Animal, entity="dog"):
    breed: Attr[str] = field(default="")


class Puppy(Dog, entity="puppy"):
    pass


class CityStats(bsonic.Document):
    city: Attr[str | None] = field(stored_name="_id")
    users: Attr[int]
    average_age: Attr[float | None] = field(default=None)


class Strict(bsonic.Document, undeclared="forbid"):
    city: Attr[str | None] = field(stored_name="_id")


class Named(bsonic.Document):
    key: Attr[str] = field(stored_name="_id")
    users: Attr[int] = field(default=0)


class Card(bsonic.Document):
    name: Attr[str] = field(read_names=("full_name",))
    kind: Attr[str] = field(default="user", min_length=1)


class Abstract(bsonic.Document, abstract=True):
    name: Attr[str]


@pytest.fixture
def client() -> bsonic.Client:
    return bsonic.Client(URI)


def stats(client: bsonic.Client) -> bsonic.Aggregation[dict[str, Any]]:
    return client.model(User).aggregate().group(User.address.city, users=bsonic.count())


def test_stages_compile_with_the_paths_of_queries(client: bsonic.Client) -> None:
    aggregation = (
        User.aggregate(client)
        .match(User.active == True, User.age >= 18)  # noqa: E712 - a condition, not a comparison
        .sort(User.age.desc(), User.name)
        .skip(5)
        .limit(10)
    )
    assert aggregation.to_pipeline() == [
        {"$match": {"$and": [{"active": {"$eq": True}}, {"age": {"$gte": 18}}]}},
        {"$sort": {"age": -1, "name": 1}},
        {"$skip": 5},
        {"$limit": 10},
    ]
    assert repr(aggregation) == "<bsonic.Aggregation User: $match, $sort, $skip, $limit → dict>"
    assert client.model(User).aggregate().to_pipeline() == []


def test_aggregations_are_immutable(client: bsonic.Client) -> None:
    base = client.model(User).aggregate().match(User.active == True)  # noqa: E712
    adults = base.match(User.age >= 18)
    assert len(base.to_pipeline()) == 1
    assert len(adults.to_pipeline()) == 2
    grouped = base.group(None, users=bsonic.count())
    assert base.to_pipeline() == [{"$match": {"active": {"$eq": True}}}]
    assert grouped.to_pipeline()[-1] == {"$group": {"_id": None, "users": {"$sum": 1}}}


def test_groups_take_a_path_several_paths_or_none(client: bsonic.Client) -> None:
    users = client.model(User).aggregate()
    assert users.group(
        User.address.city,
        users=bsonic.count(),
        age=bsonic.avg(User.age),
        score=bsonic.sum(User.score),
        youngest=bsonic.min(User.age),
        oldest=bsonic.max(User.age),
        first=bsonic.first(User.name),
        last=bsonic.last(User),
        names=bsonic.push(User.name),
        everyone=bsonic.push(User),
        tags=bsonic.add_to_set(User.tags),
    ).to_pipeline() == [
        {
            "$group": {
                "_id": "$address.city",
                "users": {"$sum": 1},
                "age": {"$avg": "$age"},
                "score": {"$sum": "$score"},
                "youngest": {"$min": "$age"},
                "oldest": {"$max": "$age"},
                "first": {"$first": "$name"},
                "last": {"$last": "$$ROOT"},
                "names": {"$push": "$name"},
                "everyone": {"$push": "$$ROOT"},
                "tags": {"$addToSet": "$tags"},
            }
        }
    ]
    assert users.group({"city": User.address.city, "active": User.active}).to_pipeline() == [
        {"$group": {"_id": {"city": "$address.city", "active": "$active"}}}
    ]
    assert users.group(None, n=bsonic.count()).to_pipeline() == [{"$group": {"_id": None, "n": {"$sum": 1}}}]
    assert users.group(User.labels["de"]).to_pipeline() == [{"$group": {"_id": "$labels.de"}}]


def test_groups_refuse_what_is_no_group(client: bsonic.Client) -> None:
    users = client.model(User).aggregate()
    with pytest.raises(TypeError, match="takes a path, an expression, a mapping"):
        users.group("$address.city")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="is empty"):
        users.group({})
    with pytest.raises(TypeError, match="takes paths"):
        users.group({"city": "$address.city"})  # type: ignore[dict-item]
    with pytest.raises(ValueError, match="start with"):
        users.group({"$city": User.address.city})
    with pytest.raises(ValueError, match="_id is the value grouped by"):
        users.group(User.name, _id=bsonic.count())
    with pytest.raises(ValueError, match=re.escape("contain '.'")):
        users.group(User.name, **{"a.b": bsonic.count()})
    with pytest.raises(TypeError, match="takes an accumulator"):
        users.group(User.name, n=1)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="by its position"):
        users.group(User.tags[0])
    with pytest.raises(TypeError, match="by its position"):
        users.group(User.name, first_tag=bsonic.first(User.tags[0]))
    with pytest.raises(TypeError, match="for updates"):
        users.group(User.tags.each())


def test_sums_and_averages_take_numbers() -> None:
    assert repr(bsonic.sum(User.age)) == "bsonic.sum(User.age)"
    assert repr(bsonic.count()) == "bsonic.count()"
    assert repr(bsonic.push(User)) == "bsonic.push(User)"
    bsonic.sum(User.online)  # durations add up as milliseconds
    bsonic.sum(F("anything"))
    with pytest.raises(
        TypeError, match=r"sum\(\) takes a path or an expression of numbers or durations; User.name is str"
    ):
        bsonic.sum(User.name)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match=re.escape("User.active is bool")):
        bsonic.sum(User.active)
    with pytest.raises(TypeError, match=r"avg\(\) takes a path or an expression of numbers; User.online is timedelta"):
        bsonic.avg(User.online)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="takes a path"):
        bsonic.min("$age")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="takes a path"):
        bsonic.add_to_set(User)  # type: ignore[arg-type]


def test_paths_name_the_documents_of_each_stage(client: bsonic.Client) -> None:
    grouped = stats(client)
    with pytest.raises(TypeError, match=r"after group\(\), the documents are the groups"):
        grouped.sort(User.name)
    with pytest.raises(TypeError, match=r"after group\(\)"):
        grouped.match(User.age > 3)
    assert grouped.sort(F("users").desc()).to_pipeline()[-1] == {"$sort": {"users": -1}}
    declared = grouped.into(CityStats)
    assert declared.match(CityStats.users > 1).sort(CityStats.city).to_pipeline()[-2:] == [
        {"$match": {"users": {"$gt": 1}}},
        {"$sort": {"_id": 1}},
    ]
    with pytest.raises(TypeError, match="the documents here are CityStats documents"):
        declared.sort(User.name)
    with pytest.raises(TypeError, match="is a path of Order"):
        client.model(User).aggregate().match(Order.total > 3)
    with pytest.raises(TypeError, match=r"relative to Address documents"):
        client.model(User).aggregate().match(Address.city == "Oslo")
    with pytest.raises(TypeError, match="for updates"):
        client.model(User).aggregate().sort(User.tags.each())
    # A raw stage keeps the paths of the documents before it: bsonic cannot know what it changed.
    raw = client.model(User).aggregate().stage(bsonic.raw_pipeline([{"$sample": {"size": 3}}]))
    assert raw.match(User.age > 3).to_pipeline()[-1] == {"$match": {"age": {"$gt": 3}}}
    # The documents of a whole-document accumulator are those of the stage.
    with pytest.raises(TypeError, match="not Order documents"):
        client.model(User).aggregate().group(None, first=bsonic.first(Order))
    with pytest.raises(TypeError, match="the groups of group"):
        grouped.group(None, first=bsonic.first(User))


def test_values_stay_values(client: bsonic.Client) -> None:
    users = client.model(User).aggregate()
    assert users.match(User.email == "$ne").to_pipeline() == [{"$match": {"email": {"$eq": "$ne"}}}]
    with pytest.raises(bsonic.ValidationError, match="expected str"):
        users.match(User.email == {"$ne": None})  # type: ignore[comparison-overlap]
    with pytest.raises(bsonic.ValidationError):
        users.match(F("anything") == {"$gt": ""})
    assert users.project(Card, kind="$name").to_pipeline() == [
        {"$project": {"_id": 0, "name": 1, "full_name": 1, "kind": {"$literal": "$name"}}}
    ]
    with pytest.raises(bsonic.ValidationError, match="Card"):
        users.project(Card, kind="")
    with pytest.raises(bsonic.ValidationError, match="expected str"):
        users.project(Card, kind={"$concat": ["$name"]})
    with pytest.raises(TypeError, match="takes a path, an expression or a value"):
        users.project(Card, kind=User.age > 3)
    aggregation = users.let(minimum=3, label="$name")
    assert aggregation._let is not None
    assert {name: value["$literal"].decode() for name, value in aggregation._let.items()} == {
        "minimum": 3,
        "label": "$name",
    }
    with pytest.raises(bsonic.InvalidDocumentError):
        users.let(rule={"$gt": 1})


@pytest.mark.parametrize("name", ["$out", "$where", "a.b", ""])
def test_names_never_become_operators_or_paths(client: bsonic.Client, name: str) -> None:
    # Names a caller may build from input (with ** or a mapping) are keys of the stages they name.
    users = client.model(User).aggregate()
    with pytest.raises(ValueError, match="refused"):
        users.group(User.address.city, **{name: bsonic.count()})
    with pytest.raises(ValueError, match="refused"):
        users.group({name: User.address.city, "age": User.age})
    with pytest.raises(ValueError, match="refused"):
        users.lookup(Order, local=User.id, foreign=Order.customer_id, into=name)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="refused"):
        users.unwind(User.tags, include_index=name)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="variable name"):
        users.let(**{name: 1})
    with pytest.raises(ValueError, match="not one of the allowed paths"):
        users.group(bsonic.path(User, name, allow=(User.email, User.age)))


def test_accumulators_take_paths_not_values() -> None:
    accumulators = (
        bsonic.sum,
        bsonic.avg,
        bsonic.min,
        bsonic.max,
        bsonic.first,
        bsonic.last,
        bsonic.push,
        bsonic.add_to_set,
    )
    for accumulator in accumulators:
        for value in ("$email", {"$function": {"body": "x"}}):
            with pytest.raises(TypeError, match="takes a path"):
                accumulator(value)  # type: ignore[arg-type]


def test_let_takes_the_names_mongodb_takes(client: bsonic.Client) -> None:
    users = client.model(User).aggregate()
    users.let(minimum=1, café=2, a_1=3)
    for name in ("Upper", "_private", "ROOT"):
        with pytest.raises(ValueError, match="variable name"):
            users.let(**{name: 1})


def test_projections_keep_the_fields_of_a_result_model(client: bsonic.Client) -> None:
    users = client.model(User).aggregate()
    projected = users.project(Card)
    assert projected.to_pipeline() == [{"$project": {"_id": 0, "name": 1, "full_name": 1, "kind": 1}}]
    assert repr(projected) == "<bsonic.Aggregation User: $project → Card>"
    assert users.project(Card, name=User.email, kind="admin").to_pipeline() == [
        {"$project": {"_id": 0, "name": "$email", "kind": {"$literal": "admin"}}}
    ]
    # Paths of the result model name the projected documents' fields.
    assert projected.match(Card.kind == "user").to_pipeline()[-1] == {"$match": {"kind": {"$eq": "user"}}}
    # A model keeps its id; a polymorphic one, its type attribute too.
    assert client.model(Animal).aggregate().project(Animal).to_pipeline() == [
        {"$project": {"_id": 1, "name": 1, "owner_id": 1, "_type": 1}}
    ]
    assert stats(client).project(CityStats, users=F("users")).to_pipeline()[-1] == {
        "$project": {"_id": 1, "users": "$users", "average_age": 1}
    }
    with pytest.raises(TypeError, match="has no field 'nickname'"):
        users.project(Card, nickname=User.name)
    with pytest.raises(TypeError, match=r"CityStats.users is required, and the documents of User's collection"):
        users.project(CityStats)
    with pytest.raises(TypeError, match=re.escape("takes a bsonic.Model, bsonic.Document or pydantic model class")):
        users.project(dict)
    with pytest.raises(TypeError, match="abstract"):
        users.project(Abstract)


def test_into_checks_that_the_documents_fit_the_result_model(client: bsonic.Client) -> None:
    users = client.model(User).aggregate()
    assert repr(stats(client).into(CityStats)) == "<bsonic.Aggregation User: $group → CityStats>"
    with pytest.raises(TypeError, match=r"CityStats.users is required, and the documents of group\(\) have no"):
        users.group(User.address.city, count=bsonic.count()).into(CityStats)
    with pytest.raises(TypeError, match=r"CityStats.users is int, which cannot hold the value of bsonic.avg"):
        users.group(User.address.city, users=bsonic.avg(User.age)).into(CityStats)
    with pytest.raises(TypeError, match=r"average_age is float \| None, which cannot hold the value of bsonic\.push"):
        users.group(User.address.city, users=bsonic.count(), average_age=bsonic.push(User.age)).into(CityStats)
    with pytest.raises(TypeError, match=r"have 'users', which Strict does not declare \(undeclared=\"forbid\"\)"):
        stats(client).into(Strict)
    users.group(User.address.city).into(Strict)
    # Counts fill any number; the sum of floats, floats only.
    users.group(User.address.city, users=bsonic.count(), average_age=bsonic.sum(User.age)).into(CityStats)
    with pytest.raises(TypeError, match="declare it as float"):
        users.group(User.address.city, users=bsonic.sum(User.score)).into(CityStats)
    # The source model's documents: their stored names.
    with pytest.raises(TypeError, match=re.escape("CityStats.users is required")):
        users.into(CityStats)
    users.into(Card)  # Card.name is User's name (Card.kind has a default)
    # After a raw stage, only reading tells.
    users.stage(bsonic.raw_pipeline([{"$replaceWith": {"users": 1}}])).into(CityStats)
    # A lookup adds its field, an unwind keeps the names.
    users.lookup(Order, local=User.id, foreign=Order.customer_id, into="users").unwind(F("users")).into(CityStats)
    with pytest.raises(TypeError, match=r"takes a bsonic\.Model, bsonic\.Document or pydantic model class, got dict"):
        users.into(dict)
    with pytest.raises(TypeError, match="got int"):
        users.into(3)  # type: ignore[arg-type]


def test_a_value_that_can_be_none_needs_a_field_that_holds_none(client: bsonic.Client) -> None:
    users = client.model(User).aggregate()
    # User.address is optional: the cities of users without one group under None.
    message = (
        "into(Named): Named.key is str, which cannot hold None, and the _id of group() is None for the documents "
        "where User.address is None or missing: declare it as str | None"
    )
    with pytest.raises(TypeError, match=re.escape(message)):
        users.group(User.address.city, users=bsonic.count()).into(Named)
    with pytest.raises(TypeError, match=re.escape("project(Named): Named.key is str, which cannot hold None")):
        users.group(User.address.city).project(Named)
    with pytest.raises(
        TypeError, match=re.escape("into(Named): Named.key is str, which cannot hold None, and group(None)")
    ):
        users.group(None, users=bsonic.count()).into(Named)
    # A field that holds None takes them, and so does a key that is never None.
    users.group(User.address.city, users=bsonic.count()).into(CityStats)
    users.group(User.name, users=bsonic.count()).into(Named)
    users.group(User.name).unwind(F("tags")).into(Named)
    # The check follows the documents through later stages.
    with pytest.raises(TypeError, match=re.escape("Named.key is str, which cannot hold None")):
        users.group(User.address.city).lookup(Order, local=F("_id"), foreign=Order.customer_id, into="o").into(Named)
    # A projected path: None where it holds None, missing (the default applies) where a field it goes through is.
    message = (
        "project(Card, name=...): Card.name is required, and User.address.city is missing where User.address is "
        "None or missing: declare it as str | None, or give it a default"
    )
    with pytest.raises(TypeError, match=re.escape(message)):
        users.project(Card, name=User.address.city)
    with pytest.raises(TypeError, match=re.escape("Card.kind is str, which cannot hold None, and User.age is None")):
        users.project(Card, name=User.name, kind=User.age)
    users.project(Card, name=User.name, kind=User.address.city)  # kind has a default


class Tagged(bsonic.Document):
    tags: Attr[list[str]] = field(default_factory=list)
    city: Attr[str] = field(default="")


class Listed(bsonic.Model, collection="listed"):
    tags: Attr[list[str] | None] = field(default=None)
    maybe: Attr[list[str | None]] = field(default_factory=list)
    labels: Attr[dict[str, int]] = field(default_factory=dict)
    scores: Attr[dict[str, int | None]] = field(default_factory=dict)
    place: Attr[Tagged | None] = field(default=None)


class Counted(bsonic.Document):
    key: Attr[int] = field(stored_name="_id")


def test_unwound_arrays_and_dict_keys_can_make_a_value_none(client: bsonic.Client) -> None:
    listed = client.model(Listed).aggregate()
    # unwind() drops the documents whose array is None, missing or empty: the element is never None...
    listed.unwind(Listed.tags).group(Listed.tags).into(Named)
    listed.unwind(Listed.tags).project(Named, key=Listed.tags)
    # ...unless it keeps them, or the elements can be None.
    with pytest.raises(TypeError, match=re.escape("where Listed.tags is empty, None or missing (unwind() with")):
        listed.unwind(Listed.tags, preserve_empty=True).group(Listed.tags).into(Named)
    with pytest.raises(
        TypeError, match=re.escape("Named.key is str, which cannot hold None, and Listed.tags is None where")
    ):
        listed.unwind(Listed.tags, preserve_empty=True).project(Named, key=Listed.tags)
    listed.unwind(Listed.tags, preserve_empty=True).unwind(Listed.tags).group(Listed.tags).into(Named)
    # It keeps a None array as None: into a field with a default too.
    with pytest.raises(TypeError, match=re.escape("Card.kind is str, which cannot hold None, and Listed.tags is None")):
        listed.unwind(Listed.tags, preserve_empty=True).project(Card, name=F("name"), kind=Listed.tags)
    with pytest.raises(TypeError, match=re.escape("where an element of Listed.maybe is None")):
        listed.unwind(Listed.maybe).group(Listed.maybe).into(Named)
    with pytest.raises(
        TypeError, match=re.escape("Named.key is str, which cannot hold None, and Listed.maybe is None")
    ):
        listed.unwind(Listed.maybe).project(Named, key=Listed.maybe)
    # A dict without the key: None in a group, missing in a projection.
    with pytest.raises(TypeError, match=re.escape("the _id of group() is None for the documents where Listed.labels")):
        listed.group(Listed.labels["de"]).into(Counted)
    with pytest.raises(TypeError, match=re.escape("is missing where Listed.labels has no key 'de'")):
        listed.project(Counted, key=Listed.labels["de"])
    # A value of the dict that can be None is None, even into a field with a default.
    with pytest.raises(TypeError, match=re.escape("Card.kind is str, which cannot hold None, and Listed.scores['de']")):
        listed.project(Card, name=F("name"), kind=Listed.scores["de"])
    # unwind() of an array inside an optional field drops the documents without that field.
    listed.unwind(Listed.place.tags).group(Listed.place.tags).into(Named)
    listed.unwind(Listed.place.tags).group(Listed.place.city).into(Named)
    with pytest.raises(TypeError, match=re.escape("where Listed.place is None or missing")):
        listed.unwind(Listed.place.tags, preserve_empty=True).group(Listed.place.city).into(Named)


def test_unwind_takes_an_array(client: bsonic.Client) -> None:
    users = client.model(User).aggregate()
    assert users.unwind(User.tags).to_pipeline() == [{"$unwind": {"path": "$tags"}}]
    assert users.unwind(User.tags, preserve_empty=True, include_index="position").to_pipeline() == [
        {"$unwind": {"path": "$tags", "preserveNullAndEmptyArrays": True, "includeArrayIndex": "position"}}
    ]
    # The array's path names one element now: elements compare with contains().
    assert users.unwind(User.tags).match(User.tags.contains("x")).to_pipeline()[-1] == {
        "$match": {"tags": {"$eq": "x"}}
    }
    with pytest.raises(TypeError, match=re.escape("User.name is str, not a list")):
        users.unwind(User.name)
    with pytest.raises(TypeError, match="takes the path of an array"):
        users.unwind("$tags")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="start with"):
        users.unwind(User.tags, include_index="$i")
    with pytest.raises(TypeError, match="preserve_empty takes a bool"):
        users.unwind(User.tags, preserve_empty=1)  # type: ignore[arg-type]


def test_expressions_take_paths_through_arrays_once_they_are_unwound(client: bsonic.Client) -> None:
    orders = client.model(Order).aggregate()
    # "$lines.qty" is the list of the lines' quantities, which $sum would take for no number.
    with pytest.raises(TypeError, match=re.escape("Order.lines.qty goes through the array 'lines'")):
        orders.group(Order.customer_id, items=bsonic.sum(Order.lines.qty))
    with pytest.raises(TypeError, match="goes through the array 'lines'"):
        orders.group(Order.lines.sku)
    with pytest.raises(TypeError, match="goes through the array 'lines'"):
        orders.project(Line, sku=Order.lines.sku)
    unwound = orders.unwind(Order.lines)
    assert unwound.group(Order.lines.sku, items=bsonic.sum(Order.lines.qty)).to_pipeline()[-1] == {
        "$group": {"_id": "$lines.sku", "items": {"$sum": "$lines.qty"}}
    }
    # Conditions and sorts take them as queries do: any element.
    assert orders.match(Order.lines.sku == "x").sort(Order.lines.qty).to_pipeline() == [
        {"$match": {"lines.sku": {"$eq": "x"}}},
        {"$sort": {"lines.qty": 1}},
    ]
    # A group starts again from its own documents.
    assert unwound.group(Order.customer_id).match(F("_id") != None).to_pipeline()[-2] == {  # noqa: E711
        "$group": {"_id": "$customer_id"}
    }
    with pytest.raises(TypeError, match="after group"):
        unwound.group(Order.customer_id).group(Order.lines.sku)


def test_lookups_join_models_of_the_same_database(client: bsonic.Client) -> None:
    users = client.model(User).aggregate()
    joined = users.lookup(Order, local=User.id, foreign=Order.customer_id, into="orders")
    assert joined.to_pipeline() == [
        {"$lookup": {"from": "orders", "localField": "_id", "foreignField": "customer_id", "as": "orders"}}
    ]
    # The paths of the model looked up name the documents it added: a list, until it is unwound.
    assert joined.match(Order.total > 10).to_pipeline()[-1] == {"$match": {"orders.total": {"$gt": 10}}}
    with pytest.raises(TypeError, match=re.escape("in 'orders', which expressions read as the list of their")):
        joined.group(User.id, spent=bsonic.sum(Order.total))
    with pytest.raises(TypeError, match=re.escape("a list of Order documents in 'orders', not one: unwind(")):
        joined.group(User.id, latest=bsonic.last(Order))
    each = joined.unwind(F("orders"))
    assert each.group(User.id, spent=bsonic.sum(Order.total), latest=bsonic.last(Order)).to_pipeline()[-1] == {
        "$group": {"_id": "$_id", "spent": {"$sum": "$orders.total"}, "latest": {"$last": "$orders"}}
    }
    with pytest.raises(TypeError, match=re.escape("goes through the array 'orders.lines'")):
        each.group(Order.lines.sku)
    assert each.unwind(Order.lines).group(Order.lines.sku).to_pipeline()[-2:] == [
        {"$unwind": {"path": "$orders.lines"}},
        {"$group": {"_id": "$orders.lines.sku"}},
    ]
    twice = joined.lookup(Order, local=User.id, foreign=Order.customer_id, into="again")
    with pytest.raises(TypeError, match="looked up into several fields"):
        twice.match(Order.total > 10)
    with pytest.raises(TypeError, match="stored in the database 'other'"):
        users.lookup(Elsewhere, local=User.id, foreign=Elsewhere.id, into="notes")
    with pytest.raises(TypeError, match="is a path of User"):
        users.lookup(Order, local=User.id, foreign=User.id, into="orders")
    with pytest.raises(TypeError, match="foreign= takes a path"):
        users.lookup(Order, local=User.id, foreign="customer_id", into="orders")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match=re.escape("contain '.'")):
        users.lookup(Order, local=User.id, foreign=Order.customer_id, into="a.b")
    with pytest.raises(TypeError, match="repository is of a model class"):
        users.lookup(Address, local=User.id, foreign=Address.city, into="a")  # type: ignore[arg-type]


def test_subclasses_of_polymorphic_models_aggregate_their_own_documents(client: bsonic.Client) -> None:
    assert client.model(Animal).aggregate().to_pipeline() == []
    assert client.model(Dog).aggregate().to_pipeline() == [{"$match": {"_type": {"$in": ["dog", "puppy"]}}}]
    assert client.model(Dog).aggregate().match(Dog.breed == "pug").to_pipeline() == [
        {"$match": {"breed": {"$eq": "pug"}, "_type": {"$in": ["dog", "puppy"]}}}
    ]
    assert client.model(Dog).aggregate().sort(Dog.name).to_pipeline()[0] == {
        "$match": {"_type": {"$in": ["dog", "puppy"]}}
    }
    # Stages that MongoDB takes only first stay first: the scope follows them.
    near = bsonic.raw_pipeline([{"$geoNear": {"near": [0, 0], "distanceField": "d"}}])
    assert Dog.aggregate(client, near).limit(5).to_pipeline() == [
        {"$geoNear": {"near": [0, 0], "distanceField": "d"}},
        {"$match": {"_type": {"$in": ["dog", "puppy"]}}},
        {"$limit": 5},
    ]
    assert Dog.aggregate(client, near).match(Dog.breed == "pug").to_pipeline() == [
        {"$geoNear": {"near": [0, 0], "distanceField": "d"}},
        {"$match": {"breed": {"$eq": "pug"}, "_type": {"$in": ["dog", "puppy"]}}},
    ]
    search = bsonic.raw_pipeline([{"$search": {"text": {"query": "rex", "path": "name"}}}])
    assert next(iter(Dog.aggregate(client, search).to_pipeline()[0])) == "$search"
    looked_up = client.model(User).aggregate().lookup(Dog, local=User.id, foreign=Dog.owner_id, into="dogs")
    assert looked_up.to_pipeline() == [
        {"$lookup": {"from": "animals", "localField": "_id", "foreignField": "owner_id", "as": "dogs"}},
        {
            "$set": {
                "dogs": {
                    "$filter": {
                        "input": "$dogs",
                        "as": "found",
                        "cond": {"$in": ["$$found._type", {"$literal": ["dog", "puppy"]}]},
                    }
                }
            }
        },
    ]


def test_raw_stages_are_marked_as_such(client: bsonic.Client) -> None:
    near = bsonic.raw_pipeline([{"$geoNear": {"near": [0, 0], "distanceField": "d"}}])
    assert client.model(User).aggregate(near).limit(5).to_pipeline() == [
        {"$geoNear": {"near": [0, 0], "distanceField": "d"}},
        {"$limit": 5},
    ]
    assert User.aggregate(client, near).to_pipeline()[0] == {"$geoNear": {"near": [0, 0], "distanceField": "d"}}
    with pytest.raises(TypeError, match="raw_pipeline"):
        client.model(User).aggregate().stage([{"$limit": 1}])  # type: ignore[arg-type]


def test_options_are_checked_when_given(client: bsonic.Client) -> None:
    users = client.model(User).aggregate()
    assert users.hint(User.by_age)._hint == "age_1"
    assert users.hint("age_1")._hint == "age_1"
    assert users.hint({"age": 1})._hint == {"age": 1}
    with pytest.raises(TypeError, match="declared on User"):
        users.hint(bsonic.Index("name"))
    with pytest.raises(TypeError, match="takes an index"):
        users.hint(3)  # type: ignore[arg-type]
    assert users.collation({"locale": "sv"})._collation == {"locale": "sv"}
    with pytest.raises(TypeError, match="collation"):
        users.collation("sv")  # type: ignore[arg-type]
    assert users.timeout(timedelta(seconds=2))._max_time == 2.0
    with pytest.raises(ValueError, match="timeout"):
        users.timeout(-1)
    assert users.batch_size(10)._batch_size == 10
    assert users.batch_size(None)._batch_size is None
    with pytest.raises(ValueError, match="batch_size"):
        users.batch_size(0)
    assert users.prefetch(0)._prefetch == 0
    assert users.allow_disk_use()._allow_disk_use is True
    with pytest.raises(TypeError, match="allow_disk_use"):
        users.allow_disk_use("yes")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="comment"):
        users.comment(3)  # type: ignore[arg-type]
    assert users.read_preference("secondaryPreferred")._read_preference == bsonic.ReadPreference.secondary_preferred()
    with pytest.raises(ValueError, match="read preference mode"):
        users.read_preference("secondaryish")  # type: ignore[arg-type]
    assert users.read_concern("majority")._read_concern == "majority"
    with pytest.raises(ValueError, match="read_concern"):
        users.read_concern("strong")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="on_decode_error"):
        users.on_decode_error("ignore")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="at least one condition"):
        users.match()
    with pytest.raises(TypeError, match="at least one path"):
        users.sort()
    with pytest.raises(ValueError, match="given twice"):
        users.sort(User.age, User.age.desc())
    with pytest.raises(ValueError, match="limit"):
        users.limit(0)
    with pytest.raises(ValueError, match="skip"):
        users.skip(-1)


def test_models_aggregate_through_their_repository(client: bsonic.Client) -> None:
    assert User.aggregate(client)._repository is client.model(User)
    with pytest.raises(TypeError, match=re.escape("aggregate() takes a bsonic.Client (or a bsonic.Session) first")):
        User.aggregate("client")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="aggregate is a name of the model API"):

        class Report(bsonic.Model, collection="reports"):
            aggregate: Attr[str]  # type: ignore[assignment]


# ---- expressions ---------------------------------------------------------------------------------


class Scored(bsonic.Document):
    email: Attr[str]
    points: Attr[float]
    year: Attr[int] = field(default=0)
    age_next: Attr[int | None] = field(default=None)


class Kept(bsonic.Document):
    sku: Attr[str | None] = field(default=None)
    qty: Attr[int]


class ByYear(bsonic.Document):
    year: Attr[int] = field(stored_name="_id")
    points: Attr[float]
    users: Attr[int] = field(default=0)


def test_projections_compute_expressions(client: bsonic.Client) -> None:
    users = client.model(User).aggregate()
    projected = users.project(
        Scored, points=User.score * 2, year=bsonic.expr.year(User.created_at), age_next=User.age + 1
    )
    assert projected.to_pipeline() == [
        {
            "$project": {
                "_id": 0,
                "email": 1,
                "points": {"$multiply": ["$score", {"$literal": 2}]},
                "year": {"$year": "$created_at"},
                "age_next": {"$add": ["$age", {"$literal": 1}]},
            }
        }
    ]
    # The field's type holds the expression's values, None too.
    with pytest.raises(
        TypeError, match=re.escape("project(Scored, year=...): Scored.year is int, and the values are float")
    ):
        users.project(Scored, points=User.score, year=User.score * 2)
    with pytest.raises(TypeError, match=r"Scored.year is int, which cannot hold None, and .* may be None: .*if_null"):
        users.project(Scored, points=User.score, year=User.age + 1)
    users.project(Scored, points=User.score, year=(User.age + 1).if_null(0))
    with pytest.raises(TypeError, match="of any type"):
        users.project(Scored, points=F("points") * 2)
    with pytest.raises(
        TypeError, match=r"project\(Scored, points=...\): User.tags\[0\] names an element by its position"
    ):
        users.project(Scored, points=User.tags[0] + "x")  # type: ignore[operator]
    # Values stay values.
    assert users.project(Card, name=bsonic.expr.concat(User.name, "$where")).to_pipeline()[0]["$project"]["name"] == {
        "$concat": ["$name", {"$literal": "$where"}]
    }


def test_groups_and_accumulators_take_expressions(client: bsonic.Client) -> None:
    users = client.model(User).aggregate()
    grouped = users.group(
        bsonic.expr.year(User.created_at),
        points=bsonic.sum(User.score * 2),
        best=bsonic.max(User.score + 1),
        names=bsonic.push(bsonic.expr.upper(User.name)),
    )
    assert grouped.to_pipeline() == [
        {
            "$group": {
                "_id": {"$year": "$created_at"},
                "points": {"$sum": {"$multiply": ["$score", {"$literal": 2}]}},
                "best": {"$max": {"$add": ["$score", {"$literal": 1}]}},
                "names": {"$push": {"$toUpper": "$name"}},
            }
        }
    ]
    assert repr(bsonic.sum(User.score * 2)).startswith("bsonic.sum(Expression(")
    grouped.into(ByYear)
    assert users.group({"year": bsonic.expr.year(User.created_at), "active": User.active}).to_pipeline() == [
        {"$group": {"_id": {"year": {"$year": "$created_at"}, "active": "$active"}}}
    ]
    # What an accumulator gives of an expression, and the _id it groups by, fill the fields that hold them.
    with pytest.raises(
        TypeError, match=re.escape("ByYear.points is float, which cannot hold the value of bsonic.avg(")
    ):
        users.group(bsonic.expr.year(User.created_at), points=bsonic.avg(User.balance * 2)).into(ByYear)
    with pytest.raises(
        TypeError, match=r"ByYear.year is int, which cannot hold None, and the _id of group\(\) is None where"
    ):
        users.group(User.age * 2, points=bsonic.sum(User.score)).into(ByYear)
    with pytest.raises(TypeError, match="takes a path or an expression of numbers or durations"):
        bsonic.sum(bsonic.expr.lower(User.email))  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="takes paths and expressions, got int"):
        users.group({"year": 2026})  # type: ignore[dict-item]
    with pytest.raises(TypeError, match=r"group\(\): points=: Order.lines.qty goes through the array 'lines'"):
        client.model(Order).aggregate().group(None, points=bsonic.sum(Order.lines.qty * 2))


def test_expressions_read_paths_that_unwind_left_out_as_missing(client: bsonic.Client) -> None:
    orders = client.model(Order).aggregate()
    kept = orders.unwind(Order.lines, preserve_empty=True)
    assert kept.group(None, items=bsonic.sum(Order.lines.qty * 2)).to_pipeline()[-1] == {
        "$group": {"_id": None, "items": {"$sum": {"$multiply": ["$lines.qty", {"$literal": 2}]}}}
    }
    with pytest.raises(
        TypeError, match=r"Kept.qty is int, which cannot hold None, and .* is None where Order.lines is empty"
    ):
        kept.project(Kept, qty=Order.lines.qty * 2)
    kept.project(Kept, qty=(Order.lines.qty * 2).if_null(0))
    # A comparison holds only where both sides have a value, as in a filter: lines.qty may be missing here.
    assert kept.match(Order.lines.qty < Order.total).to_pipeline()[-1] == {
        "$match": {"$expr": {"$and": [{"$gt": ["$lines.qty", None]}, {"$gt": ["$total", "$lines.qty"]}]}}
    }
    assert orders.unwind(Order.lines).match(Order.lines.qty < Order.total).to_pipeline()[-1] == {
        "$match": {"$expr": {"$gt": ["$total", "$lines.qty"]}}
    }


class Pushed(bsonic.Document):
    key: Attr[str | None] = field(stored_name="_id")
    values: Attr[list[int]] = field(default_factory=list)
    maybe: Attr[list[int | None]] = field(default_factory=list)


def test_pushes_of_expressions_that_may_be_none_need_elements_that_hold_none(client: bsonic.Client) -> None:
    users = client.model(User).aggregate()
    # $push adds the null of an expression, where a path's missing value adds nothing.
    users.group(None, values=bsonic.push(User.age.if_null(0) + 1), maybe=bsonic.push(User.age + 1)).into(Pushed)
    with pytest.raises(TypeError, match=r"Pushed.values is list\[int\], whose elements cannot be None, and .*if_null"):
        users.group(None, values=bsonic.push(User.age + 1)).into(Pushed)
    with pytest.raises(TypeError, match="whose elements cannot be None"):
        users.group(None, values=bsonic.add_to_set(User.age + 1)).into(Pushed)
    users.group(None, values=bsonic.push(User.score)).into(Pushed)  # a path that is never None
    kept = client.model(Order).aggregate().unwind(Order.lines, preserve_empty=True)
    with pytest.raises(TypeError, match=r"adds None for the documents where Order.lines is empty"):
        kept.group(None, values=bsonic.push(Order.lines.qty * 2)).into(Pushed)
    kept.group(None, maybe=bsonic.push(Order.lines.qty * 2)).into(Pushed)


def test_upper_lower_and_substr_of_a_missing_string_are_empty(client: bsonic.Client) -> None:
    kept = client.model(Order).aggregate().unwind(Order.lines, preserve_empty=True)
    # MongoDB gives "" for a null or missing string: a str field holds it.
    kept.project(Line, sku=bsonic.expr.upper(Order.lines.sku), qty=Order.lines.qty.if_null(0))
    kept.project(Line, sku=bsonic.expr.substr(Order.lines.sku, 0, 2), qty=Order.lines.qty.if_null(0))
    kept.group(bsonic.expr.lower(Order.lines.sku)).into(Named)
    with pytest.raises(TypeError, match="cannot hold None"):
        kept.project(Line, sku=Order.lines.sku + "!", qty=Order.lines.qty.if_null(0))


class Nicked(bsonic.Model, collection="nicked"):
    city: Attr[str]
    nick: Attr[str | None] = field(default=None)
    alias: Attr[str | None] = field(default=None, store_none=False)
    address: Attr[Address | None] = field(default=None)


class Nicks(bsonic.Document):
    city: Attr[str] = field(stored_name="_id")
    nicks: Attr[list[str]] = field(default_factory=list)
    maybe: Attr[list[str | None]] = field(default_factory=list)


def test_pushes_of_nullable_fields_need_elements_that_hold_none(client: bsonic.Client) -> None:
    users = client.model(Nicked).aggregate()
    # A None is stored as null, which $push and $addToSet add, as they add an expression's null.
    with pytest.raises(
        TypeError, match=r"Nicks.nicks is list\[str\], whose elements cannot be None, and .* Nicked.nick is None"
    ):
        users.group(Nicked.city, nicks=bsonic.push(Nicked.nick)).into(Nicks)
    with pytest.raises(TypeError, match="whose elements cannot be None"):
        users.group(Nicked.city, nicks=bsonic.add_to_set(Nicked.nick)).into(Nicks)
    users.group(Nicked.city, maybe=bsonic.push(Nicked.nick)).into(Nicks)
    users.group(Nicked.city, nicks=bsonic.push(Nicked.nick.if_null(""))).into(Nicks)
    # store_none=False leaves out the None values bsonic writes, but nulls written before or by others stay.
    with pytest.raises(TypeError, match="whose elements cannot be None"):
        users.group(Nicked.city, nicks=bsonic.add_to_set(Nicked.alias)).into(Nicks)
    # A path through a None value is missing too: only the field it ends at counts.
    users.group(Nicked.city, nicks=bsonic.push(Nicked.address.city)).into(Nicks)
    users.group(Nicked.city, nicks=bsonic.push(Nicked.city)).into(Nicks)


class Unpushed(bsonic.Document):
    key: Attr[str | None] = field(stored_name="_id")
    values: Attr[int]


def test_lookups_and_unwinds_keep_what_pushes_of_expressions_may_add(client: bsonic.Client) -> None:
    users = client.model(User).aggregate()
    pushed = users.group(F("email"), values=bsonic.push(User.age + 1))
    joined = pushed.lookup(Order, local=F("_id"), foreign=Order.customer_id, into="orders")
    with pytest.raises(TypeError, match="whose elements cannot be None"):
        joined.into(Pushed)
    # A lookup into the field replaces the list.
    pushed.lookup(Order, local=F("_id"), foreign=Order.customer_id, into="values").into(Pushed)
    # Unwound, the list's None is the field's.
    with pytest.raises(TypeError, match=r"Unpushed.values is int, which cannot hold None, and an element of 'values'"):
        pushed.unwind(F("values")).into(Unpushed)
    with pytest.raises(TypeError, match="whose elements cannot be None"):
        pushed.unwind(F("tags"), include_index="position").into(Pushed)
    pushed.unwind(F("tags"), include_index="values").into(Unpushed)  # the index replaces the list


def test_str_len_and_size_of_a_field_that_unwind_left_out_are_refused(client: bsonic.Client) -> None:
    kept = client.model(Order).aggregate().unwind(Order.lines, preserve_empty=True)
    # $strLenCP fails on the documents without lines, where lines.sku is missing.
    with pytest.raises(TypeError, match=r"Order.lines.sku is missing where Order.lines is empty.*\$strLenCP fails"):
        kept.group(None, n=bsonic.sum(bsonic.expr.str_len(Order.lines.sku)))
    with pytest.raises(TypeError, match=r"\$strLenCP fails"):
        kept.project(Kept, qty=bsonic.expr.str_len(Order.lines.sku) + 1)
    kept.group(None, n=bsonic.sum(bsonic.expr.str_len(Order.lines.sku.if_null(""))))
    client.model(Order).aggregate().unwind(Order.lines).group(None, n=bsonic.sum(bsonic.expr.str_len(Order.lines.sku)))


def test_str_len_and_size_are_refused_inside_if_null_and_match(client: bsonic.Client) -> None:
    kept = client.model(Order).aggregate().unwind(Order.lines, preserve_empty=True)
    # if_null() does not catch the error of its operand: $strLenCP fails on a missing value first.
    with pytest.raises(TypeError, match=r"\$strLenCP fails"):
        kept.group(None, n=bsonic.sum(bsonic.expr.str_len(Order.lines.sku).if_null(0)))
    with pytest.raises(TypeError, match=r"match\(\): .*\$strLenCP fails"):
        kept.match(bsonic.expr.str_len(Order.lines.sku) > 3)
    kept.match(bsonic.expr.str_len(Order.lines.sku.if_null("")) > 3)
    kept.match(Order.lines.qty > 3, Order.total > Order.lines.qty)
    client.model(Order).aggregate().unwind(Order.lines).match(bsonic.expr.str_len(Order.lines.sku) > 3)


def test_str_len_and_size_are_refused_in_every_part_of_a_condition(client: bsonic.Client) -> None:
    kept = client.model(Order).aggregate().unwind(Order.lines, preserve_empty=True)
    failing = bsonic.expr.str_len(Order.lines.sku) > 3
    defaulted = bsonic.expr.str_len(Order.lines.sku.if_null("")) > 3
    for condition in (
        (Order.total > 1, failing),  # several conditions of match(), joined with $and
        ((Order.total > 1) & failing,),
        ((Order.total > 1) | failing,),
        (~failing,),
        ((Order.total > 1) & ~((Order.total < 0) | failing),),
    ):
        with pytest.raises(TypeError, match=r"match\(\): .*\$strLenCP fails"):
            kept.match(*condition)
    kept.match(Order.total > 1, defaulted)
    kept.match((Order.total > 1) | ~defaulted)
    # A cond() of a projection: the joined user is missing where the order has no user.
    joined = (
        client.model(Order)
        .aggregate()
        .lookup(User, local=Order.customer_id, foreign=User.id, into="user")
        .unwind(F("user"), preserve_empty=True)
    )
    with pytest.raises(TypeError, match=r"User\.name is missing where .*\$strLenCP fails"):
        joined.project(Kept, qty=bsonic.expr.cond(bsonic.expr.str_len(User.name) > 3, then=1, otherwise=0))
    joined.project(Kept, qty=bsonic.expr.cond(bsonic.expr.str_len(User.name.if_null("")) > 3, then=1, otherwise=0))


class Totals(bsonic.Document):
    items: Attr[int]
    total: Attr[float] = field(default=0.0)


def test_sums_of_elements_go_in_projections_groups_and_accumulators(client: bsonic.Client) -> None:
    # #369: the elements of an array, summed without unwind().
    orders = client.model(Order).aggregate()
    items = bsonic.expr.sum_of(Order.lines, Line.qty)
    summed = {"$sum": {"$map": {"input": "$lines", "in": "$$this.qty"}}}
    assert orders.project(Totals, items=items, total=Order.total).to_pipeline()[0]["$project"]["items"] == summed
    assert orders.group(None, items=bsonic.sum(items)).to_pipeline() == [
        {"$group": {"_id": None, "items": {"$sum": summed}}}
    ]
    assert orders.group(items).to_pipeline() == [{"$group": {"_id": summed}}]
    assert orders.match(items > 2).to_pipeline() == [{"$match": {"$expr": {"$gt": [summed, {"$literal": 2}]}}}]
    # A sum is never None: a field that cannot hold None takes it, also after unwind(preserve_empty=True).
    kept = orders.unwind(Order.lines, preserve_empty=True)
    with pytest.raises(TypeError, match=r"project\(Totals, items=...\): Order.lines is one element in each document"):
        kept.project(Totals, items=items)
    # An array inside an array that unwind() made one element is one array there.
    parts = bsonic.expr.sum_of(Order.lines.parts, Part.qty)
    assert orders.unwind(Order.lines).project(Totals, items=parts).to_pipeline()[1]["$project"]["items"] == {
        "$sum": {"$map": {"input": "$lines.parts", "in": "$$this.qty"}}
    }
    with pytest.raises(TypeError, match=r"goes through the array 'lines', .* unwind"):
        orders.project(Totals, items=parts)
    # Elements' paths are refused outside sum_of() where the aggregation compiles them.
    with pytest.raises(TypeError, match=r"relative to Line documents"):
        orders.project(Totals, items=Line.qty * 2)
