"""Instance writes that take a client or a session first: ``await order.save(session)`` (#321)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

import bsonic
from bsonic import Attr, field
from bsonic.testing import memory_client


class Order(bsonic.Model, collection="iw_orders"):
    status: Attr[str] = field(default="open")
    qty: Attr[int] = field(default=1)


@pytest.fixture
async def client() -> AsyncIterator[bsonic.Client]:
    async with memory_client() as client:
        yield client


async def stored(client: bsonic.Client, order: Order) -> dict[str, Any] | None:
    return await client.model(Order).collection.find_one({"_id": order.id})


async def test_each_write_of_an_instance_read_outside_runs_in_the_session_passed(client: bsonic.Client) -> None:
    order = await Order.create(client)
    other = await Order.create(client)
    gone = await Order.create(client)
    async with client.start_session() as session:
        await session.start_transaction()
        order.status = "paid"
        assert await order.save(session) is order
        await order.update(session, Order.qty.set(2))
        other.qty = 5
        await other.put(session)
        assert await gone.delete(session) == gone
        assert client.model(Order).session is None
        # Outside the transaction, nothing happened yet.
        assert (await stored(client, order) or {})["status"] == "open"
        assert (await stored(client, other) or {})["qty"] == 1
        assert await stored(client, gone) is not None
        # The instance stays bound to the session: a later write without one runs in it too.
        order.qty = 3
        await order.save()
        await session.abort_transaction()
    assert (await stored(client, order) or {})["status"] == "open"
    assert (await stored(client, order) or {})["qty"] == 1
    assert (await stored(client, other) or {})["qty"] == 1
    assert await stored(client, gone) is not None


async def test_a_committed_session_keeps_the_writes_and_refresh_reads_in_it(client: bsonic.Client) -> None:
    order = await Order.create(client)
    async with client.start_session() as session:
        await session.start_transaction()
        await session.model(Order).update(order.id, Order.qty.set(7))
        assert order.qty == 1
        await order.refresh(session)  # sees the transaction's own write
        assert order.qty == 7
        order.status = "paid"
        await order.save(session)
        await session.commit_transaction()
    assert (await stored(client, order) or {}) | {"_id": None} == {"_id": None, "status": "paid", "qty": 7}
    order.status = "sent"
    await order.save()  # the session ended: through the client
    assert (await stored(client, order) or {})["status"] == "sent"


async def test_a_client_passed_first_binds_an_instance_no_repository_read(client: bsonic.Client) -> None:
    order = Order(qty=4)
    await order.put(client)
    assert (await stored(client, order) or {})["qty"] == 4
    order.qty = 5
    await order.save()  # bound by the put
    assert (await stored(client, order) or {})["qty"] == 5
    await order.update(client, Order.qty.increment(), returning=False)
    await order.refresh(client)
    assert order.qty == 6
    assert await order.delete(client, returning=False) is True


async def test_anything_else_first_is_refused_before_any_io(client: bsonic.Client) -> None:
    order = await Order.create(client)
    for call in (order.save, order.put, order.refresh):
        with pytest.raises(
            TypeError, match=r"Order\.\w+\(\) of an instance takes a bsonic\.Client or a bsonic\.Session"
        ):
            await call("client")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match=r"delete\(\) of an instance deletes that instance and takes no id"):
        await order.delete(order.id)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match=r"delete\(\) of an instance deletes that instance and takes no id"):
        await order.delete(client, order.id)  # type: ignore[call-overload]
    assert await stored(client, order) is not None


async def test_put_is_a_name_of_the_model_api() -> None:
    with pytest.raises(TypeError, match=r"Shelf\.put: put is a name of the model API"):

        class Shelf(bsonic.Model, collection="iw_shelves"):
            put: Attr[int]  # pyrefly: ignore[bad-override]  # type: ignore[assignment]


pydantic = pytest.importorskip("pydantic")


class Ticket(bsonic.PydanticModel, collection="iw_tickets"):
    title: str
    seats: int = 1


async def test_pydantic_instances_take_a_session_too(client: bsonic.Client) -> None:
    ticket = await Ticket.create(client, title="a")
    async with client.start_session() as session:
        await session.start_transaction()
        ticket.seats = 2
        await ticket.save(session)
        await ticket.update(session, bsonic.attr(Ticket.title).set("b"))
        await ticket.put(session)
        await session.abort_transaction()
    assert (await Ticket.get_or_raise(client, ticket.id)).seats == 1
    with pytest.raises(TypeError, match=r"Bad\.put: put is a name of the model API"):

        class Bad(bsonic.PydanticModel, collection="iw_bad"):
            put: int  # pyrefly: ignore[bad-override]  # type: ignore[assignment]
