"""Change streams without a server: arguments, resume tokens, buffering and closing."""

from __future__ import annotations

import base64
from typing import Any

import pytest

import bsonic
from bsonic import _core

#: Nothing listens on port 1: nothing in these tests connects.
UNREACHABLE = "mongodb://127.0.0.1:1/"


class ScriptedStream:
    """Stands in for the native change stream: returns the scripted batches (as raw ones), then ends."""

    def __init__(self, *batches: tuple[Any, dict[str, Any] | None]) -> None:
        self.batches = list(batches)
        self.exhausted = False
        self.closed = False

    async def next_batch(self, *, stats: object = None) -> tuple[_core.RawBatch, dict[str, Any] | None]:
        if not self.batches:
            self.exhausted = True
            return _core.RawBatch.from_documents([]), None
        events, token = self.batches.pop(0)
        self.exhausted = not self.batches
        if isinstance(events, _core.RawBatch):
            return events, token
        return _core.RawBatch.from_documents(
            [item if isinstance(item, bytes) else bytes(_core.encode(item)) for item in events]
        ), token

    def close(self) -> None:
        self.closed = True
        self.exhausted = True


def event(number: int) -> dict[str, Any]:
    return {"_id": {"_data": f"event-{number}"}, "operationType": "insert", "documentKey": {"_id": number}}


type Batch = tuple[list[dict[str, Any]], dict[str, Any] | None]


def scripted(*batches: Batch) -> tuple[bsonic.ChangeStream, ScriptedStream]:
    client = bsonic.Client(UNREACHABLE)
    native = ScriptedStream(*batches)

    async def open_stream() -> Any:
        return native

    return bsonic.ChangeStream(client, open_stream), native


async def test_the_resume_token_follows_each_change_returned() -> None:
    stream, _ = scripted(
        ([], {"_data": "start"}),
        ([event(1), event(2)], {"_data": "after-2"}),
        ([], {"_data": "later"}),
        ([event(3)], {"_data": "after-3"}),
    )
    assert repr(stream) == "<bsonic.ChangeStream not started>"
    assert stream.resume_token is None
    await stream.start()
    assert stream.resume_token == {"_data": "start"}
    assert (await anext(stream))["documentKey"] == {"_id": 1}
    assert stream.resume_token == {"_data": "event-1"}  # not past event 2, which was not read yet
    assert repr(stream) == "<bsonic.ChangeStream open, 1 buffered>"
    await anext(stream)
    assert stream.resume_token == {"_data": "after-2"}
    assert await stream.try_next() is None  # a batch without changes
    assert stream.resume_token == {"_data": "later"}
    assert [change["documentKey"]["_id"] async for change in stream] == [3]
    assert stream.resume_token == {"_data": "after-3"}
    assert not stream.alive
    assert repr(stream) == "<bsonic.ChangeStream ended>"


async def test_a_raw_stream_moves_its_token_past_a_batch_once_it_returned_it() -> None:
    def batch(*numbers: int) -> bsonic.RawBatch:
        return bsonic.RawBatch.from_documents([_core.encode(event(number)) for number in numbers])

    client = bsonic.Client(UNREACHABLE)
    # A start in the past: the opening's batch holds changes, the last of them an invalidation.
    native = ScriptedStream((batch(1, 2), {"_data": "after-2"}))

    async def open_stream() -> Any:
        return native

    stream = bsonic.RawBatchChangeStream(client, open_stream)
    await stream.start()
    assert native.exhausted
    assert stream.resume_token is None  # not past changes it has not returned
    assert stream.alive  # the opening's batch is waiting
    first = await stream.try_next()
    assert first is not None
    assert [change["documentKey"]["_id"] for change in first.decode()] == [1, 2]
    assert stream.resume_token == {"_data": "after-2"}
    assert not stream.alive
    assert await stream.try_next() is None


async def test_closing_drops_what_is_buffered_and_closes_the_native_stream() -> None:
    stream, native = scripted(([event(1), event(2)], {"_data": "after-2"}), ([], None))
    async with stream:
        assert await anext(stream)
    assert native.closed
    assert not stream.alive
    assert await stream.try_next() is None
    with pytest.raises(StopAsyncIteration):
        await anext(stream)
    assert repr(stream) == "<bsonic.ChangeStream closed>"


async def test_a_stream_closed_before_it_started_never_opens() -> None:
    opened: list[bool] = []
    client = bsonic.Client(UNREACHABLE)

    async def open_stream() -> Any:
        opened.append(True)
        return ScriptedStream()

    stream = bsonic.ChangeStream(client, open_stream)
    await stream.close()
    assert [change async for change in stream] == []
    assert opened == []


def test_arguments_are_checked_before_anything_is_sent() -> None:
    items = bsonic.Client(UNREACHABLE)["app"]["items"]
    with pytest.raises(ValueError, match="at most one of resume_after, start_after"):
        items.watch(resume_after={"_data": "00"}, start_after={"_data": "00"})
    with pytest.raises(ValueError, match="at most one of"):
        items.watch(resume_after={"_data": "00"}, start_at_operation_time=bsonic.Timestamp(1, 1))
    with pytest.raises(ValueError, match="full_document must be one of"):
        items.watch(full_document="updateLookup")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="full_document_before_change must be one of"):
        items.database.watch(full_document_before_change="yes")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match=r"start_at_operation_time must be a bsonic\.Timestamp"):
        items.database.client.watch(start_at_operation_time=1)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="resume_after must be a resume token"):
        items.watch_raw_batches(resume_after="token")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="pipeline must be a list of stages"):
        items.watch({"$match": {}})  # type: ignore[arg-type]
    # A token that came in a request: refused before anything is sent, with a ValueError a web
    # API answers 400 on, rather than the server's CommandError.
    for token in ({}, {"_data": {"$ne": None}}, {"_data": 1}, {"_data": "00", "$where": "1"}):
        with pytest.raises(ValueError, match="resume_after: not a resume token"):
            items.watch(resume_after=token)
        with pytest.raises(ValueError, match="start_after: not a resume token"):
            items.database.watch_raw_batches(start_after=token)
        text = base64.urlsafe_b64encode(_core.encode(token)).rstrip(b"=").decode("ascii")
        with pytest.raises(ValueError, match="not the text of a resume token"):
            bsonic.ResumeToken.from_text(text)
    token = bsonic.ResumeToken.from_text(bsonic.ResumeToken({"_data": "8263", "_typeBits": b"\x01"}).to_text())
    assert token == {"_data": "8263", "_typeBits": b"\x01"}
    items.watch(resume_after=token)
    with pytest.raises(ValueError, match="max_await_time"):
        items.watch(max_await_time=-1)
    with pytest.raises(ValueError, match="batch_size"):
        items.watch(batch_size=0)
    assert repr(items.watch_raw_batches()) == "<bsonic.RawBatchChangeStream not started>"


def unreadable(number: int) -> bytes:
    """The BSON of an event whose document holds a string that is not valid UTF-8."""
    data = bytes(_core.encode({**event(number), "fullDocument": {"_id": number, "title": "MARKER"}}))
    assert b"MARKER" in data
    return data.replace(b"MARKER", b"ab\xff\xfe!!")


def raw_scripted(*batches: tuple[list[bytes], dict[str, Any] | None]) -> bsonic.ChangeStream:
    native = ScriptedStream(*batches)

    async def open_stream() -> Any:
        return native

    return bsonic.ChangeStream(bsonic.Client(UNREACHABLE), open_stream)


def encoded(number: int) -> bytes:
    return bytes(_core.encode(event(number)))


async def test_an_event_that_is_not_valid_utf8_fails_its_own_read_and_the_stream_goes_on() -> None:
    stream = raw_scripted(
        ([], {"_data": "start"}),
        ([encoded(1), unreadable(2), encoded(3)], {"_data": "after-3"}),
        ([unreadable(4)], {"_data": "after-4"}),
        ([encoded(5)], {"_data": "after-5"}),
    )
    await stream.start()
    assert (await anext(stream))["documentKey"] == {"_id": 1}
    assert stream.resume_token == {"_data": "event-1"}
    with pytest.raises(bsonic.InvalidResponseError, match=r"a change event cannot be read.*goes on after it"):
        await anext(stream)
    assert stream.resume_token == {"_data": "event-2"}  # past the event that failed
    assert (await anext(stream))["documentKey"] == {"_id": 3}  # the event after it in the batch is read
    assert stream.resume_token == {"_data": "after-3"}
    with pytest.raises(bsonic.InvalidResponseError):  # a batch that holds nothing else
        await anext(stream)
    assert stream.resume_token == {"_data": "after-4"}
    assert stream.alive
    assert [change["documentKey"]["_id"] async for change in stream] == [5]
    assert stream.resume_token == {"_data": "after-5"}


async def test_try_next_raises_for_an_unreadable_event_and_reads_on() -> None:
    stream = raw_scripted(([unreadable(1), encoded(2)], {"_data": "after-2"}))
    with pytest.raises(bsonic.InvalidResponseError):
        await stream.try_next()
    change = await stream.try_next()
    assert change is not None
    assert change["documentKey"] == {"_id": 2}
    assert stream.resume_token == {"_data": "after-2"}


async def test_the_opening_batch_of_a_stream_resumed_at_an_unreadable_event_does_not_fail_start() -> None:
    stream = raw_scripted(([unreadable(1)], {"_data": "after-1"}))
    await stream.start()  # the error comes with the event, not with opening the stream
    with pytest.raises(bsonic.InvalidResponseError):
        await anext(stream)


async def test_the_token_moves_past_an_event_that_is_unreadable_outside_its_documents() -> None:
    # The invalid string is in a field name of the event itself, which no part of it can be read without.
    bad = bytes(_core.encode({**event(2), "removedFields": ["MARKER"]})).replace(b"MARKER", b"ab\xff\xfe!!")
    with pytest.raises(bsonic.InvalidResponseError):
        _core.decode(bad)
    with pytest.raises(bsonic.InvalidResponseError):
        _core.decode_change(bad)
    stream = raw_scripted(([encoded(1), bad, encoded(3)], {"_data": "after-3"}))
    await stream.start()
    await anext(stream)
    with pytest.raises(bsonic.InvalidResponseError, match=r"resume_token is past it"):
        await anext(stream)
    assert stream.resume_token == {"_data": "event-2"}  # past it, as the error says
    assert (await anext(stream))["documentKey"] == {"_id": 3}


async def test_an_event_that_does_not_start_with_its_token_leaves_the_token_where_it_was() -> None:
    bad = bytes(_core.encode({"operationType": "insert", "_id": {"_data": "event-2"}, "x": "MARKER"})).replace(
        b"MARKER", b"ab\xff\xfe!!"
    )
    stream = raw_scripted(([encoded(1), bad, encoded(3)], {"_data": "after-3"}))
    await stream.start()
    await anext(stream)
    with pytest.raises(bsonic.InvalidResponseError, match=r"its token could not be read"):
        await anext(stream)
    assert stream.resume_token == {"_data": "event-1"}


async def test_an_event_whose_token_is_badly_framed_fails_its_own_read_only() -> None:
    bad = bytearray(unreadable(2))
    bad[9:13] = (10_000).to_bytes(4, "little")  # the token's length disagrees with the bytes
    stream = raw_scripted(([encoded(1), bytes(bad), encoded(3)], {"_data": "after-3"}))
    await stream.start()
    await anext(stream)
    with pytest.raises(bsonic.BsonicError):
        await anext(stream)
    assert (await anext(stream))["documentKey"] == {"_id": 3}
    assert stream.resume_token == {"_data": "after-3"}
