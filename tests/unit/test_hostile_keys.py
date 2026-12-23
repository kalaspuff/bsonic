"""Keys chosen to be slow: documents whose keys come from user input cost what others of their size do.

A decoder keeps the key strings it made (in a hash map), and ``save()`` looks up the keys of the
document it read. Whoever picks a document's keys (the labels of a dict field, the extra values of
a pydantic model) must not be able to make those lookups slow: they run on the event loop's
thread. The tests time hostile keys against ordinary ones of the same length in the same process,
so that a slow machine slows both.
"""

from __future__ import annotations

import itertools
import time
from collections.abc import Callable
from typing import Any

import pytest

import bsonic
from bsonic import _core
from bsonic._schema import schema_of

MASK = 2**64 - 1
LETTERS = b"abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"

#: How much longer hostile keys may take than ordinary ones: they took 30 to 170 times as long
#: when their lookups were quadratic, and take as long now (the rest is noise).
SLOWER = 8


class Labelled(bsonic.Model, collection="hostile_keys"):
    """A model with a dict field, whose keys are data."""

    id: bsonic.Attr[int] = bsonic.id_field()
    many: bsonic.Attr[list[dict[str, bool]]] = bsonic.field(default_factory=list)


def _fx_keys(count: int) -> list[str]:
    """Keys of 48 bytes with one FxHash (as the model decoder hashed them, their length first).

    A step of FxHash can be undone, so for any 8 bytes there are 8 more that lead to a chosen
    state. Three blocks of 16 bytes, each picked from blocks that lead to the same state, make as
    many keys as there are combinations.
    """
    multiplier = 0x517CC1B727220A95
    inverse = pow(multiplier, -1, 2**64)

    def rotated(state: int) -> int:
        return ((state << 5) | (state >> 59)) & MASK

    each = next(size for size in itertools.count(2) if size**3 >= count)
    state, target, stages = (48 * multiplier) & MASK, 0x0123456789ABCDEF, []
    for _ in range(3):
        blocks: list[bytes] = []
        for letters in itertools.product(LETTERS, repeat=8):
            first = bytes(reversed(letters))
            after = ((rotated(state) ^ int.from_bytes(first, "little")) * multiplier) & MASK
            second = (rotated(after) ^ (target * inverse)) & MASK
            last = second.to_bytes(8, "little")
            if last.isascii() and last.decode().isprintable() and not set(last) & set(b"$."):
                blocks.append(first + last)
                if len(blocks) == each:
                    break
        stages.append(blocks)
        state = target
    return [b"".join(parts).decode() for parts in itertools.islice(itertools.product(*stages), count)]


def _fnv_keys(count: int) -> list[str]:
    """Keys of 8 bytes that share the bits of FNV-1a (as the dict decoder hashed them) that a hash map
    of up to 7,168 keys looks at: the lowest 13, for the place, and the highest 7, for the tag."""
    prime, low = 0x100000001B3, 2**13 - 1
    inverse = pow(prime, -1, 2**13)
    # The low bits before the last two letters, for each two letters that lead to the low bits 0.
    before: dict[int, list[tuple[int, int]]] = {}
    end = 0xFF  # what `str` hashes after its bytes, undone from the low bits 0
    for first, second in itertools.product(LETTERS, repeat=2):
        state = (((end * inverse) & low) ^ second) * inverse & low
        before.setdefault(state ^ first, []).append((first, second))
    found: list[str] = []
    for prefix in itertools.product(LETTERS, repeat=6):
        state = 0xCBF29CE484222325
        for byte in prefix:
            state = ((state ^ byte) * prime) & MASK
        for first, second in before.get(state & low, ()):
            hashed = state
            for byte in (first, second, 0xFF):
                hashed = ((hashed ^ byte) * prime) & MASK
            assert hashed & low == 0
            if hashed >> 57 == 0x2A:
                found.append(bytes((*prefix, first, second)).decode())
                if len(found) == count:
                    return found
    raise AssertionError("unreachable")


def _ordinary(like: list[str]) -> list[str]:
    """As many different keys, as long as those of ``like``."""
    return [f"{index:0{len(like[0])}}" for index in range(len(like))]


def _seconds(call: Callable[[], object]) -> float:
    """How long ``call`` takes: the least of several runs, which a stall of the machine leaves out.

    (Not the thread's CPU time, which Windows counts in steps of 15 ms.)
    """

    def once() -> float:
        start = time.perf_counter()
        call()
        return time.perf_counter() - start

    return min(once() for _ in range(10))


@pytest.mark.parametrize("make", [_fx_keys, _fnv_keys], ids=["fx", "fnv"])
def test_colliding_keys_decode_as_fast_as_others(make: Callable[[int], list[str]]) -> None:
    hostile = make(2_000)
    assert len(set(hostile)) == 2_000
    plan = schema_of(Labelled).plan

    def document(keys: list[str]) -> bytes:
        return _core.encode({"_id": 1, "many": [dict.fromkeys(keys, True)] * 5})

    def seconds(keys: list[str], decode: Callable[[bytes], Any]) -> float:
        data = document(keys)
        return _seconds(lambda: decode(data))

    def model(data: bytes) -> Any:
        return _core.decode_model(plan, data).many

    def batch(data: bytes) -> Any:
        return _core.RawBatch.from_documents([data]).decode()[0]["many"]

    for decode in (model, batch):
        assert decode(document(hostile)) == [dict.fromkeys(hostile, True)] * 5  # each key as it was stored
        assert seconds(hostile, decode) < SLOWER * seconds(_ordinary(hostile), decode)


@pytest.mark.parametrize("keys", ["replaced", "reversed"])
def test_a_diff_of_other_keys_takes_time_in_proportion_to_them(keys: str) -> None:
    def seconds(count: int) -> float:
        before = [f"a{index:07}" for index in range(count)]
        after = before[::-1] if keys == "reversed" else [f"b{index:07}" for index in range(count)]
        old = _core.encode({"_id": 1, **dict.fromkeys(before, True)})
        new = _core.RawDocument(_core.encode({"_id": 1, **dict.fromkeys(after, False)}))
        changed, removed = _core.diff_documents(new, old)
        assert changed is not None
        assert list(changed) == after
        assert (list(removed) if removed is not None else []) == ([] if keys == "reversed" else before)
        return _seconds(lambda: _core.diff_documents(new, old))

    # Sixteen times the keys: 16 times the time in proportion, 256 times when quadratic.
    assert seconds(16_000) < 64 * seconds(1_000)
