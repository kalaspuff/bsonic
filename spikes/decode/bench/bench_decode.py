"""Decoding: raw BSON (documents one after another, as a reply's batch holds them) to dicts and
to model instances, in Rust and with PyMongo's C decoder plus Python.

    python bench/bench_decode.py [--quick] [--no-gc] [--only SUBSTRING]
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from functools import cache
from typing import Any

import bson
import data
import harness
import models
import spike_decode as sd
from bson.codec_options import CodecOptions
from pydantic import TypeAdapter

TZ_AWARE = CodecOptions(tz_aware=True)


@cache
def raw(n: int) -> bytes:
    return data.encoded(n)


def warm_up() -> None:
    """Builds each model's first instances with its constructor, as an application would: an
    instance dict replaced on a class's first instances slows the class's later instances
    (CPython stops sharing their keys), which would make the results depend on which variant
    happened to run first."""
    sd.configure()
    first = sd.decode_dicts(raw(10))
    models.user_from_dict(first[0])
    models.slots_user_from_dict(first[0])
    models.guarded_user_from_dict(first[0])
    models.NUser.model_validate(first[0])


def variants() -> dict[str, Callable[[int], Callable[[], Any]]]:
    warm_up()
    user = sd.plan_for(models.User)
    user_setattr = sd.plan_for(models.User, "setattr")
    slots = sd.plan_for(models.SlotsUser)
    slots_setattr = sd.plan_for(models.SlotsUser, "setattr")
    pydantic = sd.plan_for(models.NUser)
    guarded = sd.plan_for(models.GuardedUser)
    users_adapter = TypeAdapter(list[models.NUser])
    p_users_adapter = TypeAdapter(list[models.PUser])

    def native(fn: Callable[[bytes], Any]) -> Callable[[int], Callable[[], Any]]:
        def factory(n: int) -> Callable[[], Any]:
            sd.configure()
            buffer = raw(n)
            return lambda: fn(buffer)

        return factory

    def safe(fn: Callable[[bytes], Any]) -> Callable[[int], Callable[[], Any]]:
        def factory(n: int) -> Callable[[], Any]:
            sd.configure(safe=True)
            buffer = raw(n)
            return lambda: fn(buffer)

        return factory

    def bson_oid(fn: Callable[[bytes], Any]) -> Callable[[int], Callable[[], Any]]:
        def factory(n: int) -> Callable[[], Any]:
            sd.configure(objectid="bson")
            buffer = raw(n)
            return lambda: fn(buffer)

        return factory

    chosen = {
        # ---- to dicts
        "dicts: PyMongo bson.decode_all (tz_aware)": native(lambda b: bson.decode_all(b, TZ_AWARE)),
        "dicts: PyMongo bson.decode_all (default: naive datetimes)": native(bson.decode_all),
        "dicts: Rust (shared keys, Rust ObjectId)": native(sd.decode_dicts),
        "dicts: Rust (shared keys, bson.ObjectId)": bson_oid(sd.decode_dicts),
        "dicts: Rust (a new key string per key)": native(lambda b: sd.decode_dicts(b, share_keys=False)),
        "dicts: Rust via the bson crate's raw iterator": native(sd.decode_dicts_bson_crate),
        # ---- to dataclasses
        "dataclass: PyMongo dicts + User(**...) in Python": native(
            lambda b: [models.user_from_dict(d) for d in bson.decode_all(b, TZ_AWARE)]
        ),
        "dataclass: Rust plan, __dict__ set from Rust": native(lambda b: sd.decode_models(b, user)),
        "dataclass: Rust plan, setattr per field": native(lambda b: sd.decode_models(b, user_setattr)),
        "slots dataclass: PyMongo dicts + SlotsUser(**...)": native(
            lambda b: [models.slots_user_from_dict(d) for d in bson.decode_all(b, TZ_AWARE)]
        ),
        "slots dataclass: Rust plan, slot offsets": native(lambda b: sd.decode_models(b, slots)),
        "slots dataclass: Rust plan, setattr per field": native(lambda b: sd.decode_models(b, slots_setattr)),
        # ---- to pydantic
        "pydantic: PyMongo dicts + model_validate per doc": native(
            lambda b: [models.PUser.model_validate(d) for d in bson.decode_all(b, TZ_AWARE)]
        ),
        "pydantic: PyMongo dicts + TypeAdapter(list).validate_python": native(
            lambda b: p_users_adapter.validate_python(bson.decode_all(b, TZ_AWARE))
        ),
        "pydantic: PyMongo dicts + model_construct (nested by hand)": native(
            lambda b: [models.pydantic_construct(d) for d in bson.decode_all(b, TZ_AWARE)]
        ),
        "pydantic: Rust dicts + model_validate per doc": native(
            lambda b: [models.NUser.model_validate(d) for d in sd.decode_dicts(b)]
        ),
        "pydantic: Rust dicts + TypeAdapter(list).validate_python": native(
            lambda b: users_adapter.validate_python(sd.decode_dicts(b))
        ),
        "pydantic: Rust plan, built as model_construct does": native(lambda b: sd.decode_models(b, pydantic)),
        # ---- safe PyO3 calls only (object.__new__ called, setattr per field)
        "dicts: Rust, safe PyO3 calls only": safe(sd.decode_dicts),
        "dataclass: Rust plan, safe PyO3 calls only (setattr)": safe(lambda b: sd.decode_models(b, user_setattr)),
        "slots dataclass: Rust plan, safe PyO3 calls only (setattr)": safe(lambda b: sd.decode_models(b, slots)),
        "pydantic: Rust plan, safe PyO3 calls only (object.__setattr__)": safe(lambda b: sd.decode_models(b, pydantic)),
        # ---- slots dataclasses with their own __setattr__ (validation on assignment)
        "guarded slots dataclass: PyMongo dicts + GuardedUser(**...)": native(
            lambda b: [models.guarded_user_from_dict(d) for d in bson.decode_all(b, TZ_AWARE)]
        ),
        "guarded slots dataclass: Rust plan, slot offsets": native(lambda b: sd.decode_models(b, guarded)),
        "guarded slots dataclass: Rust plan, safe PyO3 calls only (object.__setattr__)": safe(
            lambda b: sd.decode_models(b, guarded)
        ),
    }
    if sd.LIMITED_API:  # bson.ObjectId's slot offset is not reachable through the stable ABI
        del chosen["dicts: Rust (shared keys, bson.ObjectId)"]
    return chosen


def attribute_reads() -> dict[str, Callable[[int], Callable[[], Any]]]:
    """Reading every field of every instance once, by how the instances were built."""

    def read_all(users: list[Any]) -> int:
        total = 0
        for u in users:
            u.id, u.name, u.email, u.status, u.age, u.score, u.balance, u.active
            u.verified, u.created_at, u.updated_at, u.address, u.tags, u.items, u.notes
            total += 1
        return total

    def factory(build: Callable[[bytes], list[Any]]) -> Callable[[int], Callable[[], Any]]:
        def make(n: int) -> Callable[[], Any]:
            sd.configure()
            users = build(raw(n))
            return lambda: read_all(users)

        return make

    user = sd.plan_for(models.User)
    user_setattr = sd.plan_for(models.User, "setattr")
    slots = sd.plan_for(models.SlotsUser)
    pydantic = sd.plan_for(models.NUser)
    return {
        "dataclass built by __init__ (Python)": factory(
            lambda b: [models.user_from_dict(d) for d in bson.decode_all(b)]
        ),
        "dataclass, __dict__ set from Rust": factory(lambda b: sd.decode_models(b, user)),
        "dataclass, setattr from Rust": factory(lambda b: sd.decode_models(b, user_setattr)),
        "slots dataclass, slot offsets from Rust": factory(lambda b: sd.decode_models(b, slots)),
        "pydantic, model_validate": factory(lambda b: [models.NUser.model_validate(d) for d in sd.decode_dicts(b)]),
        "pydantic, built from Rust": factory(lambda b: sd.decode_models(b, pydantic)),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--quick", action="store_true", help="1, 100 and 10,000 documents only")
    parser.add_argument("--no-gc", action="store_true", help="disable the cyclic GC while timing")
    parser.add_argument("--only", default="", help="variants whose label contains this")
    parser.add_argument("--suffix", default="", help="added to the results file name")
    args = parser.parse_args()
    sizes = (1, 100, 10_000) if args.quick else harness.SIZES
    print(
        f"Python {sys.version.split()[0]}, limited API: {sd.LIMITED_API}, average document {len(raw(1000)) / 1000:.0f} bytes"
    )
    chosen = {label: factory for label, factory in variants().items() if args.only in label}
    decode = harness.run_table("decode", chosen, sizes, gc_enabled=not args.no_gc)
    reads = harness.run_table("reads", attribute_reads(), (10_000,)) if not args.only else None
    suffix = ("-nogc" if args.no_gc else "") + ("-abi3" if sd.LIMITED_API else "") + args.suffix
    if args.only and not sd.LIMITED_API:
        suffix += "-only"  # a partial run does not replace the full results
    harness.save(f"decode{suffix}", {"decode": decode, "reads": reads, "document_bytes": len(raw(1000)) / 1000})


if __name__ == "__main__":
    main()
