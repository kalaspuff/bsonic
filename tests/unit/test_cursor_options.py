"""The options of a find()'s cursor (sort(), skip(), limit()): set until its query is sent, refused after."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

import bsonic
from bsonic.cursor import Cursor, RawBatchCursor

#: Nothing listens on port 1: nothing in these tests connects.
UNREACHABLE = "mongodb://127.0.0.1:1/"


async def test_options_are_refused_while_the_first_read_is_in_flight() -> None:
    # The query's arguments are read when it is sent: an option set while its answer is on the way
    # would change nothing, so it is refused as after the read.
    sent = asyncio.Event()
    answer = asyncio.Event()
    options: dict[str, Any] = {"sort": None, "skip": None, "limit": None}
    seen: list[dict[str, Any]] = []

    async def start() -> tuple[list[dict[str, Any]], None]:
        seen.append(dict(options))
        sent.set()
        await answer.wait()
        return [{"_id": 1}], None

    cursor = Cursor(bsonic.Client(UNREACHABLE), start, options=options)
    cursor.sort("n", -1).limit(1)
    reading = asyncio.ensure_future(cursor.to_list())
    await sent.wait()
    for set_option in (lambda: cursor.sort("n"), lambda: cursor.limit(2), lambda: cursor.skip(1)):
        with pytest.raises(RuntimeError, match=r"sets what the query asks for, which was sent when the cursor"):
            set_option()
    answer.set()
    assert await reading == [{"_id": 1}]
    assert seen == [{"sort": {"n": -1}, "skip": None, "limit": 1}]
    assert options == {"sort": {"n": -1}, "skip": None, "limit": 1}  # nothing the refusals changed


async def test_a_raw_batch_cursor_refuses_them_while_its_first_read_is_in_flight() -> None:
    sent = asyncio.Event()
    answer = asyncio.Event()

    async def start() -> tuple[bsonic.RawBatch, None]:
        sent.set()
        await answer.wait()
        raise LookupError("no batch")

    cursor = RawBatchCursor(bsonic.Client(UNREACHABLE), start, options={})
    reading = asyncio.ensure_future(anext(cursor))
    await sent.wait()
    with pytest.raises(RuntimeError, match=r"skip\(\) sets what the query asks for"):
        cursor.skip(1)
    answer.set()
    with pytest.raises(LookupError):
        await reading
    cursor.skip(1)  # the query failed: nothing was read, and the next read sends it again
