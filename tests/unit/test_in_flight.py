"""The fetch of a cursor's next batch that a cancelled read leaves to the next read (``InFlight``)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from bsonic._utils import FetchLostError, InFlight


class Fetches:
    """Fetches that wait until the test lets them answer (or fail), counted."""

    def __init__(self) -> None:
        self.started = 0
        self.answer: asyncio.Future[str] | None = None

    async def fetch(self) -> str:
        self.started += 1
        self.answer = asyncio.get_running_loop().create_future()
        return await self.answer


async def started(fetches: Fetches) -> None:
    """Lets the read start the fetch, and the fetch wait for its answer."""
    while fetches.answer is None or fetches.answer.done():  # noqa: ASYNC110 - steps the loop until the fetch waits
        await asyncio.sleep(0)


async def cancelled(read: asyncio.Task[Any], fetches: Fetches) -> None:
    await started(fetches)
    read.cancel()
    with pytest.raises(asyncio.CancelledError):
        await read


async def test_a_cancelled_read_leaves_its_fetch_to_the_next_read() -> None:
    in_flight: InFlight[str] = InFlight()
    fetches = Fetches()
    await cancelled(asyncio.create_task(in_flight.run(fetches.fetch)), fetches)
    assert in_flight.pending
    assert fetches.answer is not None
    fetches.answer.set_result("batch")
    assert await in_flight.run(fetches.fetch) == "batch"
    assert fetches.started == 1
    assert not in_flight.pending


async def test_the_error_of_a_fetch_whose_read_was_cancelled_goes_to_the_next_read_unlogged() -> None:
    reported: list[dict[str, Any]] = []
    asyncio.get_running_loop().set_exception_handler(lambda _, context: reported.append(context))
    in_flight: InFlight[str] = InFlight()
    fetches = Fetches()
    await cancelled(asyncio.create_task(in_flight.run(fetches.fetch)), fetches)
    assert fetches.answer is not None
    fetches.answer.set_exception(ValueError("the cursor is gone"))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    with pytest.raises(ValueError, match="the cursor is gone"):
        await in_flight.run(fetches.fetch)
    assert reported == []


async def test_cancelling_the_fetch_while_a_read_waits_loses_it() -> None:
    in_flight: InFlight[str] = InFlight()
    fetches = Fetches()
    read = asyncio.create_task(in_flight.run(fetches.fetch))
    await started(fetches)
    in_flight.cancel()
    with pytest.raises(FetchLostError, match="cancelled"):
        await read
    with pytest.raises(FetchLostError, match="before a read took its answer"):
        await in_flight.run(fetches.fetch)
    assert fetches.started == 1


def test_a_fetch_left_in_an_event_loop_that_stopped_is_lost_unless_it_answered() -> None:
    fetches = Fetches()

    async def leave(in_flight: InFlight[str], *, answer: bool) -> None:
        await cancelled(asyncio.create_task(in_flight.run(fetches.fetch)), fetches)
        if answer:
            assert fetches.answer is not None
            fetches.answer.set_result("batch")
            await asyncio.sleep(0)

    answered: InFlight[str] = InFlight()
    asyncio.run(leave(answered, answer=True))
    assert asyncio.run(answered.run(fetches.fetch)) == "batch"
    lost: InFlight[str] = InFlight()
    asyncio.run(leave(lost, answer=False))  # stopping the loop cancels the fetch
    with pytest.raises(FetchLostError, match="another event loop"):
        asyncio.run(lost.run(fetches.fetch))
    with pytest.raises(FetchLostError, match="before a read took its answer"):
        asyncio.run(lost.run(fetches.fetch))
    assert fetches.started == 2
