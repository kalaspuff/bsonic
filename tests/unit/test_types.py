"""The BSON types bsonic owns: ObjectId and bsonic.types."""

from __future__ import annotations

import copy
import itertools
import pickle
from datetime import UTC, datetime, timedelta, timezone

import pytest

from bsonic import Binary, Code, Int64, MaxKey, MinKey, ObjectId, Regex, Timestamp


def test_new_object_ids_are_unique_and_count_up() -> None:
    ids = [ObjectId() for _ in range(1000)]
    assert len(set(ids)) == 1000
    # The time, then a value of the process, then a counter that starts at a random value and wraps
    # at 2**24 (#24): ids made in the same second increase until the counter wraps.
    assert [oid.binary[:4] for oid in ids] == sorted(oid.binary[:4] for oid in ids)
    assert len({oid.binary[4:9] for oid in ids}) == 1
    counters = [int.from_bytes(oid.binary[9:]) for oid in ids]
    assert all(after == (before + 1) % 2**24 for before, after in itertools.pairwise(counters))


def test_object_ids_parse_hex_bytes_and_copies() -> None:
    oid = ObjectId("0123456789abcdef01234567")
    assert str(oid) == "0123456789abcdef01234567"
    assert repr(oid) == "ObjectId('0123456789abcdef01234567')"
    assert ObjectId(oid.binary) == oid
    assert ObjectId(oid) == oid
    assert ObjectId("0123456789ABCDEF01234567") == oid
    assert hash(ObjectId(str(oid))) == hash(oid)
    assert oid != "0123456789abcdef01234567"


@pytest.mark.parametrize("value", ["xyz", "0123456789abcdef0123456", "0123456789abcdef012345678", b"short", ""])
def test_invalid_object_ids_are_refused(value: str | bytes) -> None:
    with pytest.raises(ValueError, match="ObjectId"):
        ObjectId(value)
    assert not ObjectId.is_valid(value)


def test_object_ids_take_only_str_bytes_or_object_ids() -> None:
    with pytest.raises(TypeError, match="takes a str"):
        ObjectId(12)  # type: ignore[arg-type]
    assert not ObjectId.is_valid(12)
    assert not ObjectId.is_valid(None)
    assert ObjectId.is_valid("0123456789abcdef01234567")


def test_object_ids_know_when_they_were_created() -> None:
    # The id's seconds and datetime.now() are read from clocks that may disagree by their granularity
    # (Windows': an id made at 18:18:24.998885 said 18:18:25, #205): a second of room on both sides.
    before = datetime.now(UTC) - timedelta(seconds=1)
    oid = ObjectId()
    assert before <= oid.generation_time <= datetime.now(UTC) + timedelta(seconds=1)
    assert oid.generation_time.tzinfo is UTC


def test_object_ids_from_a_datetime_bound_ranges() -> None:
    moment = datetime(2026, 3, 1, 12, 0, 0, 500_000, tzinfo=timezone(timedelta(hours=1)))
    lower = ObjectId.from_datetime(moment)
    assert lower.generation_time == datetime(2026, 3, 1, 11, 0, 0, tzinfo=UTC)
    assert lower.binary[4:] == bytes(8)
    assert ObjectId.from_datetime(moment + timedelta(seconds=1)) > lower
    with pytest.raises(ValueError, match="aware"):
        ObjectId.from_datetime(datetime(2026, 3, 1))
    with pytest.raises(ValueError, match="1970 to 2106"):
        ObjectId.from_datetime(datetime(1960, 1, 1, tzinfo=UTC))


def test_object_ids_pickle_and_copy() -> None:
    oid = ObjectId()
    assert pickle.loads(pickle.dumps(oid)) == oid
    assert copy.copy(oid) is oid
    assert copy.deepcopy(oid) is oid


def test_object_ids_order_by_their_bytes() -> None:
    low, high = ObjectId("000000000000000000000001"), ObjectId("ff0000000000000000000000")
    assert low < high
    assert high >= low
    assert sorted([high, low]) == [low, high]


def test_int64_is_an_int() -> None:
    value = Int64(7)
    assert value == 7
    assert isinstance(value, int)
    assert repr(value) == "Int64(7)"
    assert pickle.loads(pickle.dumps(value)) == 7


def test_binary_checks_its_fields() -> None:
    assert Binary(b"x", 128) == Binary(b"x", 128)
    assert Binary(b"x", 128) != Binary(b"x", 129)
    with pytest.raises(TypeError, match="bytes"):
        Binary("text", 5)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="0 to 255"):
        Binary(b"x", 256)


def test_timestamps_order_and_check_their_range() -> None:
    assert Timestamp(1, 2) < Timestamp(1, 3) < Timestamp(2, 0)
    with pytest.raises(ValueError, match=r"Timestamp\.time"):
        Timestamp(-1, 0)
    with pytest.raises(ValueError, match=r"Timestamp\.increment"):
        Timestamp(0, 2**32)


def test_regex_checks_its_flags_and_pattern() -> None:
    assert Regex("^a", "i").flags == "i"
    with pytest.raises(ValueError, match="flags"):
        Regex("a", "g")
    with pytest.raises(ValueError, match="NUL"):
        Regex("a\0b")


def test_code_compares_by_value() -> None:
    assert Code("x", {"a": 1}) == Code("x", {"a": 1})
    assert Code("x") != Code("x", {})


def test_min_and_max_keys_are_singletons_that_sort_at_the_ends() -> None:
    assert MinKey() is MinKey()
    assert MaxKey() is MaxKey()
    assert MinKey() != MaxKey()
    assert MinKey() < 0 < MaxKey()  # type: ignore[operator]
    assert MinKey() <= MinKey()
    assert MaxKey() >= MaxKey()
    assert not MinKey() < MinKey()
    assert pickle.loads(pickle.dumps(MinKey())) is MinKey()
    assert repr(MaxKey()) == "MaxKey()"
    assert len({MinKey(), MinKey(), MaxKey()}) == 2
