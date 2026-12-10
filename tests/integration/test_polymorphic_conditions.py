"""Conditions on a field that a subclass declares, through a query of its polymorphic base (issue #436, ADR 0061).

``Dog`` and ``Cat`` both store a ``toy``, of different types: ``Dog.toy == x`` in a query of
``Pet`` means a dog's toy, so it finds dogs only, wherever the condition goes.
"""

from __future__ import annotations

from typing import Any

import pytest

import bsonic
from bsonic import Attr, Ref, attr, field


class Ball(bsonic.Model, collection="pc_balls"):
    id: Attr[int] = bsonic.id_field()
    color: Attr[str] = field(default="")


class Mouse(bsonic.Model, collection="pc_mice"):
    id: Attr[int] = bsonic.id_field()


class Pet(bsonic.Model, collection="pc_pets", type_attribute="kind"):
    name: Attr[str] = field(default="")


class Mammal(Pet, entity="mammal"):
    legs: Attr[int] = field(default=4)


class Dog(Mammal, entity="dog"):
    toy: Attr[Ref[Ball] | None] = field(default=None)
    level: Attr[int] = field(default=0)
    best: Attr[int] = field(default=0)


class Cat(Mammal, entity="cat"):
    toy: Attr[Ref[Mouse] | None] = field(default=None)
    level: Attr[str] = field(default="")


class Fish(Pet, entity="fish"):
    fins: Attr[int] = field(default=2)


async def _pets(client: bsonic.Client) -> None:
    """Rex (a dog with ball 1), Max (a dog with ball 2), Tom (a cat with mouse 1), Nemo (a fish)."""
    await Ball.create(client, id=1, color="red")
    await Ball.create(client, id=2, color="blue")
    await Mouse.create(client, id=1)
    await Dog.create(client, name="rex", toy=Ref(Ball, 1), level=3, best=2)
    await Dog.create(client, name="max", toy=Ref(Ball, 2), level=1, best=2)
    await Cat.create(client, name="tom", toy=Ref(Mouse, 1), level="high")
    await Fish.create(client, name="nemo")


async def _names(query: bsonic.Query[Any]) -> list[str]:
    return sorted(pet.name for pet in await query.all())


async def test_a_condition_on_a_subclass_field_finds_that_subclass_only(models: bsonic.Client) -> None:
    await _pets(models)
    pets = models.model(Pet)
    assert await _names(pets.find(attr(Dog.toy) == Ref(Ball, 1))) == ["rex"]
    assert await _names(pets.find(attr(Cat.toy) == Ref(Mouse, 1))) == ["tom"]
    assert await _names(pets.find(attr(Dog.toy).is_in([Ref(Ball, 1), Ref(Ball, 2)]))) == ["max", "rex"]
    assert await _names(pets.find(attr(Dog.toy) != None)) == ["max", "rex"]  # noqa: E711
    assert await _names(pets.find(attr(Dog.toy) == None)) == []  # noqa: E711 - cats and fish have no dog's toy
    # != is a condition on dogs' toys: dogs whose toy is another
    assert await _names(pets.find(attr(Dog.toy) != Ref(Ball, 1))) == ["max"]
    # ~ negates the whole condition, entity included: every pet but a dog with that toy
    assert await _names(pets.find(~(attr(Dog.toy) == Ref(Ball, 1)))) == ["max", "nemo", "tom"]
    # | keeps each side's entities
    either = (attr(Dog.toy) == Ref(Ball, 2)) | (attr(Cat.toy) == Ref(Mouse, 1))
    assert await _names(pets.find(either)) == ["max", "tom"]
    assert await _names(pets.find(~either)) == ["nemo", "rex"]
    assert await _names(pets.find((Dog.level >= 1) & (Pet.name != "max"))) == ["rex"]
    assert await _names(pets.find(Cat.level == "high")) == ["tom"]
    # A field that the base declares is every entity's: no scope.
    assert await _names(pets.find(Dog.name == "tom")) == ["tom"]
    # A field of an intermediate class is the field of its entities and of their subclasses.
    assert await _names(pets.find(Dog.legs == 4)) == ["max", "rex", "tom"]
    assert await _names(models.model(Mammal).find(Dog.level >= 1)) == ["max", "rex"]
    # The subclass's own query is as before.
    assert await _names(models.model(Dog).find(attr(Dog.toy) == Ref(Ball, 1))) == ["rex"]
    assert await models.model(Cat).find(Cat.level != "").count() == 1
    # A comparison of fields (an expression) is scoped too.
    assert await _names(pets.find(Dog.level > Dog.best)) == ["rex"]
    assert await _names(pets.find(Dog.level + Dog.best <= 3)) == ["max"]
    # Counts and reads of one document follow.
    assert await pets.find(attr(Dog.toy) == Ref(Ball, 1)).count() == 1
    assert await pets.find(Cat.toy != None).count() == 1  # noqa: E711
    assert await pets.find(attr(Dog.toy) == Ref(Ball, 1)).exists()
    found = await pets.find_one(attr(Cat.toy) == Ref(Mouse, 1))
    assert isinstance(found, Cat)


async def test_writes_through_the_base_leave_other_subclasses_alone(models: bsonic.Client) -> None:
    await _pets(models)
    pets = models.model(Pet)
    changed = await pets.find(attr(Dog.toy) == Ref(Ball, 1)).update(Pet.name.set("rex2"))
    assert changed.matched_count == 1
    assert await _names(pets.find()) == ["max", "nemo", "rex2", "tom"]
    assert (await pets.update_many(attr(Cat.toy) == Ref(Mouse, 1), Pet.name.set("tom2"))).matched_count == 1
    assert await _names(pets.find()) == ["max", "nemo", "rex2", "tom2"]
    assert await pets.delete_many(attr(Dog.toy) == Ref(Ball, 1)) == 1
    assert await _names(pets.find()) == ["max", "nemo", "tom2"]
    assert await pets.find(attr(Cat.toy) == Ref(Mouse, 1)).delete() == 1
    assert await _names(pets.find()) == ["max", "nemo"]
    updated = await pets.find_one_and_update(Dog.level == 1, Pet.name.set("max2"))
    assert updated is not None
    assert await _names(pets.find()) == ["max2", "nemo"]


async def test_updates_through_the_base_of_a_subclass_field_are_refused(models: bsonic.Client) -> None:
    # Dog.toy.set(ball) through Pet would set the cat Tom's toy too, a Ref[Mouse] (#454): refused
    # before anything is sent; the subclass's repository writes dogs only.
    await _pets(models)
    pets, dogs = models.model(Pet), models.model(Dog)
    refused = r"Dog\.toy is a field that Dog declares, .* client\.model\(Dog\)"
    with pytest.raises(ValueError, match=refused):
        await pets.find(Pet.name.is_in(["rex", "tom"])).update(Dog.toy.set(Ref(Ball, 2)))
    with pytest.raises(ValueError, match=refused):
        await pets.update_many(Pet.name == "tom", Dog.toy.set(None))
    with pytest.raises(ValueError, match=refused):
        await pets.find_one_and_update(Pet.name == "tom", Dog.toy.set(Ref(Ball, 2)))
    tom = await pets.find_one(Pet.name == "tom")
    assert isinstance(tom, Cat)
    assert tom.toy == Ref(Mouse, 1)
    changed = await dogs.find(Pet.name.is_in(["rex", "tom"])).update(Dog.toy.set(Ref(Ball, 2)))
    assert changed.matched_count == 1
    rex = await dogs.find_one(Dog.name == "rex")
    assert rex is not None
    assert rex.toy == Ref(Ball, 2)


async def test_join_and_fetch_of_a_subclass_reference_through_the_base(models: bsonic.Client) -> None:
    await _pets(models)
    pets = models.model(Pet)
    joined = await pets.find().join(Dog.toy, Ball.color == "red").all()
    assert [pet.name for pet in joined] == ["rex"]
    assert isinstance(joined[0], Dog)
    assert joined[0].toy is not None
    assert joined[0].toy.value == await models.model(Ball).get(1)
    assert await pets.find().join(Dog.toy, Ball.color == "red").count() == 1
    assert await pets.find().join(Dog.toy, Ball.color.is_in(["red", "blue"])).count() == 2
    assert len(await pets.find().join(Dog.toy, Ball.color == "red").ids()) == 1
    # A join without conditions keeps every document, and loads the dogs' toys.
    every = await pets.find().sort(Pet.name).join(Dog.toy).all()
    assert [pet.name for pet in every] == ["max", "nemo", "rex", "tom"]
    rex = every[2]
    assert isinstance(rex, Dog)
    assert rex.toy is not None
    assert rex.toy.value == await models.model(Ball).get(1)
    tom = every[3]
    assert isinstance(tom, Cat)
    assert tom.toy == Ref(Mouse, 1)
    assert tom.toy is not None
    assert not tom.toy.fetched
    for read in (
        await pets.find().sort(Pet.name).fetch(Dog.toy).all(),
        [await pets.find(Cat.name == "tom").fetch(Dog.toy).first()],
    ):
        cats = [pet for pet in read if isinstance(pet, Cat)]
        assert cats
        assert all(cat.toy is not None and not cat.toy.fetched for cat in cats)


async def test_aggregation_matches_and_lookups_of_a_subclass_field(models: bsonic.Client) -> None:
    await _pets(models)
    pets = models.model(Pet)
    matched = await pets.aggregate().match(attr(Dog.toy) == Ref(Ball, 1)).all()
    assert [pet["name"] for pet in matched] == ["rex"]
    looked = await pets.aggregate().sort(Pet.name).lookup(Dog.toy, into="balls").all()
    found = {row["name"]: [ball["color"] for ball in row["balls"]] for row in looked}
    assert found == {"max": ["blue"], "nemo": [], "rex": ["red"], "tom": []}  # not tom's mouse 1 as ball 1
