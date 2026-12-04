"""Encoding: model instances (built by their constructors, as application code builds them) to
BSON, in Rust through the model's plan and with PyMongo's C encoder after turning them into dicts.

    python bench/bench_encode.py
"""

from __future__ import annotations

import dataclasses
import sys
from collections.abc import Callable
from typing import Any

import bson
import data
import harness
import models
import spike_decode as sd
from bson.codec_options import CodecOptions

SIZES = (1, 10_000)


def instances(n: int) -> dict[str, list[Any]]:
    dicts = bson.decode_all(data.encoded(n), CodecOptions(tz_aware=True))
    native = sd.decode_dicts(data.encoded(n))
    return {
        "dicts": data.documents(n),
        # PyMongo encodes its own ObjectId; the Rust paths get the Rust one (bsonic's).
        "users_bson": [models.user_from_dict(d) for d in dicts],
        "users": [models.user_from_dict(d) for d in native],
        "slots": [models.slots_user_from_dict(d) for d in native],
        "pydantic": [models.PUser.model_validate(d) for d in dicts],
        "npydantic": [models.NUser.model_validate(d) for d in native],
    }


def variants() -> dict[str, Callable[[int], Callable[[], Any]]]:
    user = sd.plan_for(models.User)
    slots = sd.plan_for(models.SlotsUser)
    pydantic = sd.plan_for(models.NUser)

    def make(fn: Callable[[dict[str, list[Any]]], Any], *, safe: bool = False) -> Callable[[int], Callable[[], Any]]:
        def factory(n: int) -> Callable[[], Any]:
            sd.configure()
            inputs = instances(n)
            sd.configure(safe=safe)
            return lambda: fn(inputs)

        return factory

    return {
        "PyMongo bson.encode: dicts": make(lambda i: [bson.encode(d) for d in i["dicts"]]),
        "PyMongo: dataclass -> dict by hand -> bson.encode": make(
            lambda i: [bson.encode(models.user_to_dict(u)) for u in i["users_bson"]]
        ),
        "PyMongo: dataclass -> dataclasses.asdict -> bson.encode": make(
            lambda i: [bson.encode(dataclasses.asdict(u)) for u in i["users_bson"]]
        ),
        "PyMongo: pydantic -> model_dump(by_alias) -> bson.encode": make(
            lambda i: [bson.encode(m.model_dump(by_alias=True)) for m in i["pydantic"]]
        ),
        "Rust: dicts": make(lambda i: sd.encode_dicts(i["dicts"])),
        "Rust: dataclass plan": make(lambda i: sd.encode_models(i["users"], user)),
        "Rust: dataclass plan, kept in Rust (no bytes objects)": make(
            lambda i: sd.encode_models(i["users"], user, out="rust")
        ),
        "Rust: slots dataclass plan": make(lambda i: sd.encode_models(i["slots"], slots)),
        "Rust: pydantic plan": make(lambda i: sd.encode_models(i["npydantic"], pydantic)),
        # Safe PyO3 calls only: getattr per field, str.to_str().
        "Rust, safe PyO3 only: dicts": make(lambda i: sd.encode_dicts(i["dicts"]), safe=True),
        "Rust, safe PyO3 only: dataclass plan": make(lambda i: sd.encode_models(i["users"], user), safe=True),
        "Rust, safe PyO3 only: slots dataclass plan": make(lambda i: sd.encode_models(i["slots"], slots), safe=True),
        "Rust, safe PyO3 only: pydantic plan": make(lambda i: sd.encode_models(i["npydantic"], pydantic), safe=True),
    }


def main() -> None:
    print(f"Python {sys.version.split()[0]}")
    table = harness.run_table("encode", variants(), SIZES)
    harness.save("encode", {"encode": table})


if __name__ == "__main__":
    main()
