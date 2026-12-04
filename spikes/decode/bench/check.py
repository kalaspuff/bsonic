"""Correctness of the prototype's fast paths, before anything is timed:

* Rust-decoded dicts equal PyMongo's; dataclasses equal those built by their constructors;
  pydantic models built from Rust equal model_validate()'s (fields, model_dump, fields_set);
* encoding gives the bytes bson.encode gives;
* wrong types, `$` keys and corrupt BSON are refused (a mutation fuzz must never crash).

    python bench/check.py
"""

from __future__ import annotations

import random
import struct
import unittest.mock
from typing import Any

import bson
import data
import models
import spike_decode as sd
from bson.codec_options import CodecOptions


def normalized(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: normalized(item) for key, item in value.items()}
    if isinstance(value, list):
        return [normalized(item) for item in value]
    if isinstance(value, (sd.ObjectId, bson.ObjectId)):
        return ("oid", str(value))
    return value


def main() -> None:
    sd.configure()
    docs = data.documents(2000)
    raw = data.encoded(2000)
    expected = bson.decode_all(raw, CodecOptions(tz_aware=True))
    native = sd.decode_dicts(raw)

    assert [normalized(d) for d in native] == [normalized(d) for d in expected]
    assert [normalized(d) for d in sd.decode_dicts(raw, share_keys=False)] == [normalized(d) for d in expected]
    assert [normalized(d) for d in sd.decode_dicts_bson_crate(raw)] == [normalized(d) for d in expected]
    for mode in ("bson_call",) if sd.LIMITED_API else ("bson", "bson_call"):
        sd.configure(objectid=mode)
        decoded = sd.decode_dicts(raw)
        assert all(type(d["_id"]) is bson.ObjectId for d in decoded)
        assert decoded == expected
    sd.configure()

    user, user_setattr = sd.plan_for(models.User), sd.plan_for(models.User, "setattr")
    slots, slots_setattr = sd.plan_for(models.SlotsUser), sd.plan_for(models.SlotsUser, "setattr")
    pydantic = sd.plan_for(models.NUser)
    built = [models.user_from_dict(d) for d in native]
    assert sd.decode_models(raw, user) == built
    assert sd.decode_models(raw, user_setattr) == built
    assert sd.decode_models(raw, slots) == [models.slots_user_from_dict(d) for d in native]
    assert sd.decode_models(raw, slots_setattr) == [models.slots_user_from_dict(d) for d in native]
    assert sd.decode_models(raw, sd.plan_for(models.GuardedUser)) == [models.guarded_user_from_dict(d) for d in native]
    validated = [models.NUser.model_validate(d) for d in native]
    constructed = sd.decode_models(raw, pydantic)
    assert constructed == validated
    assert [m.model_dump() for m in constructed] == [m.model_dump() for m in validated]
    assert [m.model_fields_set for m in constructed] == [m.model_fields_set for m in validated]
    assert all(m.__pydantic_extra__ is None and m.__pydantic_private__ is None for m in constructed)
    # A document without its optional field: the default, and not in model_fields_set.
    without_notes = {key: value for key, value in docs[0].items() if key != "notes"}
    (partial,) = sd.decode_models(bson.encode(without_notes), pydantic)
    assert partial.notes is None and "notes" not in partial.model_fields_set
    assert (
        partial.model_fields_set
        == models.NUser.model_validate(sd.decode_dicts(bson.encode(without_notes))[0]).model_fields_set
    )

    # Safe PyO3 calls only: the same results.
    sd.configure(safe=True)
    assert [normalized(d) for d in sd.decode_dicts(raw)] == [normalized(d) for d in expected]
    assert sd.decode_models(raw, user) == built
    assert sd.decode_models(raw, slots) == [models.slots_user_from_dict(d) for d in native]
    guarded = sd.plan_for(models.GuardedUser)
    assert sd.decode_models(raw, guarded) == [models.guarded_user_from_dict(d) for d in native]
    safe_constructed = sd.decode_models(raw, pydantic)
    assert safe_constructed == validated
    assert [m.model_fields_set for m in safe_constructed] == [m.model_fields_set for m in validated]
    (safe_partial,) = sd.decode_models(bson.encode(without_notes), pydantic)
    assert safe_partial.model_fields_set == partial.model_fields_set
    assert sd.encode_dicts(docs) == [bson.encode(d) for d in docs]
    assert sd.encode_models(built, user) == [bson.encode(d) for d in docs]
    assert sd.encode_models(sd.decode_models(raw, slots), slots) == [bson.encode(d) for d in docs]
    assert sd.encode_models(constructed, pydantic) == [bson.encode(d) for d in docs]
    sd.configure()

    reference = [bson.encode(d) for d in docs]
    assert sd.encode_dicts(docs) == reference
    assert sd.encode_dicts(expected) == reference  # PyMongo's decoded dicts (with bson.Int64)
    assert sd.encode_models(built, user) == reference
    assert sd.encode_models(sd.decode_models(raw, slots), slots) == reference
    assert sd.encode_models(constructed, pydantic) == reference
    assert sd.encode_models(validated, pydantic) == reference
    assert sd.encode_models(built, user, out="bytes") == raw
    assert sd.encode_model(built[0], user) == reference[0]

    def refused(call: Any, error: type[Exception]) -> None:
        try:
            call()
        except error:
            return
        raise AssertionError(f"not refused: {call}")

    refused(lambda: sd.encode_dicts([{"name": {"$gt": ""}}]), ValueError)
    refused(lambda: sd.encode_dicts([{"$where": "1"}]), ValueError)
    refused(lambda: sd.decode_models(bson.encode({**docs[0], "age": "old"}), user), TypeError)
    refused(lambda: sd.decode_models(bson.encode({**docs[0], "address": "nowhere"}), user), TypeError)
    refused(lambda: sd.decode_models(bson.encode({k: v for k, v in docs[0].items() if k != "age"}), user), ValueError)
    wrong = models.user_from_dict(native[0])
    wrong.age = "old"
    refused(lambda: sd.encode_model(wrong, user), TypeError)
    refused(lambda: sd.decode_dicts(raw[:-3]), ValueError)
    # Slot offsets are read only from instances of the plan's class.
    refused(lambda: sd.encode_model(5, slots), TypeError)
    refused(lambda: sd.encode_models([built[0]], slots), TypeError)
    refused(lambda: sd.encode_models([models.slots_user_from_dict(native[0]), 5], slots), TypeError)

    class Impostor:  # isinstance(Impostor(), SlotsUser) is True: it claims the class
        @property
        def __class__(self) -> type:
            return models.SlotsUser

    assert isinstance(Impostor(), models.SlotsUser)
    assert isinstance(unittest.mock.Mock(spec=models.SlotsUser), models.SlotsUser)
    refused(lambda: sd.encode_model(Impostor(), slots), TypeError)
    refused(lambda: sd.encode_model(unittest.mock.Mock(spec=models.SlotsUser), slots), TypeError)
    refused(lambda: sd.encode_models([unittest.mock.Mock(spec=models.SlotsUser)], slots), TypeError)

    # Mutation fuzz: whole documents with a few bytes changed decode or raise, never crash.
    rng = random.Random(7)
    sample = raw[: sum(struct.unpack_from("<i", raw, offset)[0] for offset in _offsets(raw, 3))]
    for _ in range(20_000):
        buffer = bytearray(sample)
        for _ in range(rng.randint(1, 4)):
            buffer[rng.randrange(len(buffer))] = rng.randrange(256)
        for call in (
            lambda b: sd.decode_dicts(b),
            lambda b: sd.decode_models(b, user),
            lambda b: sd.decode_models(b, slots),
        ):
            try:
                call(bytes(buffer))
            except (ValueError, TypeError, UnicodeDecodeError, OverflowError):
                pass
    print("check: ok")


def _offsets(raw: bytes, count: int) -> list[int]:
    offsets, at = [], 0
    for _ in range(count):
        offsets.append(at)
        at += struct.unpack_from("<i", raw, at)[0]
    return offsets


if __name__ == "__main__":
    main()
