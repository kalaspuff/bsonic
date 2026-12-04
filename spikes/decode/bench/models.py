"""The benchmark's document shape as plain dataclasses, slots dataclasses and pydantic models.

Fifteen fields: strings, ints (int32 and int64), a float, bools, datetimes, an ObjectId, a nested
document, a list of strings, a list of small subdocuments, and an optional string.
"""

from __future__ import annotations

import dataclasses
import datetime
from typing import Any

import bson
from pydantic import BaseModel, ConfigDict, Field
from spike_decode import ObjectId as NativeObjectId

# Annotations of the dataclasses (they do not validate: the plan reads them as "objectid").
ObjectId = NativeObjectId


@dataclasses.dataclass
class Address:
    street: str
    city: str
    zip: str
    country: str


@dataclasses.dataclass
class Item:
    sku: str
    qty: int
    price: float


@dataclasses.dataclass
class User:
    id: ObjectId
    name: str
    email: str
    status: str
    age: int
    score: float
    balance: int
    active: bool
    verified: bool
    created_at: datetime.datetime
    updated_at: datetime.datetime
    address: Address
    tags: list[str]
    items: list[Item]
    notes: str | None = None


@dataclasses.dataclass(slots=True)
class SlotsAddress:
    street: str
    city: str
    zip: str
    country: str


@dataclasses.dataclass(slots=True)
class SlotsItem:
    sku: str
    qty: int
    price: float


@dataclasses.dataclass(slots=True)
class SlotsUser:
    id: ObjectId
    name: str
    email: str
    status: str
    age: int
    score: float
    balance: int
    active: bool
    verified: bool
    created_at: datetime.datetime
    updated_at: datetime.datetime
    address: SlotsAddress
    tags: list[str]
    items: list[SlotsItem]
    notes: str | None = None


class Guarded:
    """Validation on assignment, as a model's own `__setattr__` (a trivial check here)."""

    __slots__ = ()

    def __setattr__(self, name: str, value: Any) -> None:
        if value is NotImplemented:
            raise TypeError(f"{name}: NotImplemented is not a value")
        object.__setattr__(self, name, value)


@dataclasses.dataclass(slots=True)
class GuardedAddress(Guarded):
    street: str
    city: str
    zip: str
    country: str


@dataclasses.dataclass(slots=True)
class GuardedItem(Guarded):
    sku: str
    qty: int
    price: float


@dataclasses.dataclass(slots=True)
class GuardedUser(Guarded):
    id: ObjectId
    name: str
    email: str
    status: str
    age: int
    score: float
    balance: int
    active: bool
    verified: bool
    created_at: datetime.datetime
    updated_at: datetime.datetime
    address: GuardedAddress
    tags: list[str]
    items: list[GuardedItem]
    notes: str | None = None


def pydantic_models(object_id: type) -> tuple[type[BaseModel], type[BaseModel], type[BaseModel]]:
    """Pydantic models whose `id` is an `object_id` (bson.ObjectId or the Rust class)."""

    class PAddress(BaseModel):
        street: str
        city: str
        zip: str
        country: str

    class PItem(BaseModel):
        sku: str
        qty: int
        price: float

    class PUser(BaseModel):
        model_config = ConfigDict(arbitrary_types_allowed=True, validate_by_name=True, validate_by_alias=True)

        id: object_id = Field(alias="_id")  # type: ignore[valid-type]
        name: str
        email: str
        status: str
        age: int
        score: float
        balance: int
        active: bool
        verified: bool
        created_at: datetime.datetime
        updated_at: datetime.datetime
        address: PAddress
        tags: list[str]
        items: list[PItem]
        notes: str | None = None

    return PUser, PAddress, PItem


PUser, PAddress, PItem = pydantic_models(bson.ObjectId)
NUser, NAddress, NItem = pydantic_models(NativeObjectId)


# ---- the Python baselines -------------------------------------------------------------------


def user_from_dict(d: dict[str, Any]) -> User:
    """A dataclass from a PyMongo dict, as hand-written code (or a simple ODM) builds one."""
    return User(
        id=d["_id"],
        name=d["name"],
        email=d["email"],
        status=d["status"],
        age=d["age"],
        score=d["score"],
        balance=d["balance"],
        active=d["active"],
        verified=d["verified"],
        created_at=d["created_at"],
        updated_at=d["updated_at"],
        address=Address(**d["address"]),
        tags=d["tags"],
        items=[Item(**item) for item in d["items"]],
        notes=d.get("notes"),
    )


def slots_user_from_dict(d: dict[str, Any]) -> SlotsUser:
    return SlotsUser(
        id=d["_id"],
        name=d["name"],
        email=d["email"],
        status=d["status"],
        age=d["age"],
        score=d["score"],
        balance=d["balance"],
        active=d["active"],
        verified=d["verified"],
        created_at=d["created_at"],
        updated_at=d["updated_at"],
        address=SlotsAddress(**d["address"]),
        tags=d["tags"],
        items=[SlotsItem(**item) for item in d["items"]],
        notes=d.get("notes"),
    )


def guarded_user_from_dict(d: dict[str, Any]) -> GuardedUser:
    return GuardedUser(
        id=d["_id"],
        name=d["name"],
        email=d["email"],
        status=d["status"],
        age=d["age"],
        score=d["score"],
        balance=d["balance"],
        active=d["active"],
        verified=d["verified"],
        created_at=d["created_at"],
        updated_at=d["updated_at"],
        address=GuardedAddress(**d["address"]),
        tags=d["tags"],
        items=[GuardedItem(**item) for item in d["items"]],
        notes=d.get("notes"),
    )


def pydantic_construct(d: dict[str, Any]) -> BaseModel:
    """`model_construct()` done right: nested models have to be constructed too (it does not)."""
    values = dict(d)
    values["id"] = values.pop("_id")
    values["address"] = PAddress.model_construct(**values["address"])
    values["items"] = [PItem.model_construct(**item) for item in values["items"]]
    return PUser.model_construct(**values)


def user_to_dict(user: User) -> dict[str, Any]:
    """A dataclass as a dict for PyMongo, by hand (`dataclasses.asdict` deep-copies everything)."""
    return {
        "_id": user.id,
        "name": user.name,
        "email": user.email,
        "status": user.status,
        "age": user.age,
        "score": user.score,
        "balance": user.balance,
        "active": user.active,
        "verified": user.verified,
        "created_at": user.created_at,
        "updated_at": user.updated_at,
        "address": {
            "street": user.address.street,
            "city": user.address.city,
            "zip": user.address.zip,
            "country": user.address.country,
        },
        "tags": user.tags,
        "items": [{"sku": item.sku, "qty": item.qty, "price": item.price} for item in user.items],
        "notes": user.notes,
    }
