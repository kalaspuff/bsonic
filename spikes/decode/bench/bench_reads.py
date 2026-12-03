"""Reading fields of decoded instances, by how a model keeps its values: an instance dict, slots,
pydantic, or a Python data descriptor per field that reads the instance dict (how a model gets
typed query paths on the class, `User.name == ...`, with descriptors).

    python bench/bench_reads.py
"""

from __future__ import annotations

import dataclasses
import sys
from typing import Any

import data
import harness
import models
import spike_decode as sd


class Field:
    """A data descriptor: the value on instances (from the instance dict), itself on the class."""

    def __set_name__(self, owner: type, name: str) -> None:
        self.name = name

    def __get__(self, instance: Any, owner: type | None = None) -> Any:
        if instance is None:
            return self
        return instance.__dict__[self.name]

    def __set__(self, instance: Any, value: Any) -> None:
        instance.__dict__[self.name] = value


@dataclasses.dataclass
class DescriptorUser(models.User):
    """models.User, with a descriptor for each field (values stay in the instance dict)."""


for _name in [field.name for field in dataclasses.fields(models.User)]:
    descriptor = Field()
    descriptor.__set_name__(DescriptorUser, _name)
    setattr(DescriptorUser, _name, descriptor)


def read_all(users: list[Any]) -> int:
    total = 0
    for u in users:
        u.id, u.name, u.email, u.status, u.age, u.score, u.balance, u.active
        u.verified, u.created_at, u.updated_at, u.address, u.tags, u.items, u.notes
        total += 1
    return total


def main() -> None:
    print(f"Python {sys.version.split()[0]}")
    sd.configure()
    raw = data.encoded(10_000)
    user = sd.plan_for(models.User)
    built = {
        "dataclass, values in the instance dict": sd.decode_models(raw, user),
        "slots dataclass": sd.decode_models(raw, sd.plan_for(models.SlotsUser)),
        "pydantic model": sd.decode_models(raw, sd.plan_for(models.NUser)),
        "a Python data descriptor per field": sd.decode_models(raw, sd.plan_for(DescriptorUser, "dict")),
    }
    rows = {}
    for label, users in built.items():
        seconds = harness.measure(lambda users=users: read_all(users))
        rows[label] = seconds
        print(f"{label:<45} {seconds / 10_000 / 15 * 1e9:5.1f} ns per field read", flush=True)
    harness.save("reads", {"reads": rows})


if __name__ == "__main__":
    main()
