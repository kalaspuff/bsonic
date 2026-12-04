"""The client's lifecycle against a server: interpreter exit, shutdown, fork, several event loops.

Scenarios that end the interpreter or fork it run in a fresh one.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import textwrap
import threading

import pytest

import bsonic


def run_script(source: str, uri: str, timeout: float = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(source)],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env={**os.environ, "BSONIC_TEST_URI": uri},
    )


def test_the_interpreter_exits_with_an_open_client_and_cursor(mongodb_uri: str) -> None:
    completed = run_script(
        """
        import asyncio, os
        import bsonic

        async def main():
            client = bsonic.Client(os.environ["BSONIC_TEST_URI"])
            items = client["bsonic_exit"]["items"]
            await items.insert_many([{"n": n} for n in range(10)])
            cursor = items.find({}, batch_size=2)
            await anext(cursor)
            await client.drop_database("bsonic_exit")
            print("done")

        asyncio.run(main())
        """,
        mongodb_uri,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "done"


def test_calls_after_the_runtime_shut_down_raise(mongodb_uri: str) -> None:
    completed = run_script(
        """
        import asyncio, os
        import bsonic
        from bsonic import _core

        async def main():
            client = bsonic.Client(os.environ["BSONIC_TEST_URI"])
            await client.ping()
            _core._shutdown()
            try:
                await client.ping()
            except bsonic.ShutdownError as error:
                print("ShutdownError", error.retryable)

        asyncio.run(main())
        """,
        mongodb_uri,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "ShutdownError False"


def test_atexit_hooks_registered_later_can_still_use_bsonic(mongodb_uri: str) -> None:
    completed = run_script(
        """
        import asyncio, atexit, os
        import bsonic

        client = bsonic.Client(os.environ["BSONIC_TEST_URI"])

        def at_exit():
            asyncio.run(client.ping())
            print("pinged")

        atexit.register(at_exit)
        """,
        mongodb_uri,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "pinged"


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork()")
def test_a_forked_child_creates_its_own_client(mongodb_uri: str) -> None:
    completed = run_script(
        """
        import asyncio, os, warnings
        import bsonic

        warnings.simplefilter("ignore", DeprecationWarning)  # fork() with threads
        uri = os.environ["BSONIC_TEST_URI"]
        inherited = bsonic.Client(uri)
        before = bsonic.ObjectId()

        async def ping(client):
            await client.ping()
            return "pinged"

        async def enter_and_ping(client):
            await client.__aenter__()  # its event task runs on this loop, left open over the fork
            return await ping(client)

        loop = asyncio.new_event_loop()
        print(loop.run_until_complete(enter_and_ping(inherited)), flush=True)
        pid = os.fork()
        if pid == 0:
            try:
                asyncio.run(ping(inherited))
            except bsonic.ShutdownError as error:
                print("ShutdownError", "fork()" in str(error), flush=True)
            print(asyncio.run(ping(bsonic.Client(uri))), flush=True)
            print("new ids", bsonic.ObjectId().binary[4:9] != before.binary[4:9], flush=True)
            # The connections are the parent's: closing the client here closes nothing, at once.
            asyncio.run(asyncio.wait_for(inherited.close(), 10))
            print("closed", inherited.closed, flush=True)
            os._exit(0)
        _, status = os.waitpid(pid, 0)
        print("child exit", os.waitstatus_to_exitcode(status))
        print(loop.run_until_complete(ping(inherited)))
        loop.run_until_complete(inherited.__aexit__(None, None, None))
        loop.close()
        """,
        mongodb_uri,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.split("\n")[:-1] == [
        "pinged",
        "ShutdownError True",
        "pinged",
        "new ids True",
        "closed True",
        "child exit 0",
        "pinged",
    ]


def test_one_client_serves_several_event_loops_and_threads(mongodb_uri: str) -> None:
    """Threads with an event loop each share a client that none of them connected yet: they
    connect at the same moment (in parallel on free-threaded Python) and get one native client."""
    client = bsonic.Client(mongodb_uri)
    connected: list[bsonic.Event] = []
    client.on("client.connected", connected.append)
    database = f"bsonic_loops_{bsonic.ObjectId()}"
    start = threading.Barrier(4)
    results: dict[int, list[dict[str, object]]] = {}

    async def work(number: int) -> list[dict[str, object]]:
        collection = client[database][f"items_{number}"]
        start.wait(timeout=30)
        documents = [{"_id": n, "thread": number, "tags": [f"t{n % 3}"] * 3, "at": {"n": float(n)}} for n in range(200)]
        await collection.insert_many(documents)
        for _ in range(5):
            assert await collection.find({}, sort={"_id": 1}, batch_size=7).to_list() == documents
        return await collection.find({"_id": {"$lt": 3}}, sort={"_id": 1}).to_list()

    def run(number: int) -> None:
        results[number] = asyncio.run(work(number))

    threads = [threading.Thread(target=run, args=(number,)) for number in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    async def drop() -> None:
        await client.drop_database(database)
        await client.close()

    asyncio.run(drop())
    assert sorted(results) == [0, 1, 2, 3]
    for number, found in results.items():
        assert [document["thread"] for document in found] == [number] * 3
    assert len(connected) == 1


def test_a_client_entered_on_one_loop_closes_from_another(mongodb_uri: str) -> None:
    """``close()`` from another thread's loop: the event task of the loop that entered the client
    cannot be awaited there, and stops by itself."""
    client = bsonic.Client(mongodb_uri)
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever)
    thread.start()
    try:
        asyncio.run_coroutine_threadsafe(client.__aenter__(), loop).result(timeout=30)
        pump = client._pump_task
        assert pump is not None

        async def stopped() -> bool:
            await pump
            return True

        asyncio.run(asyncio.wait_for(client.close(), 30))
        assert client.closed
        assert asyncio.run_coroutine_threadsafe(stopped(), loop).result(timeout=30)
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=30)
        loop.close()


async def test_server_events_reach_hooks(mongodb_uri: str) -> None:
    changes: list[bsonic.Event] = []
    client = bsonic.Client(mongodb_uri)
    client.on("server.changed", changes.append)
    async with client:
        await client.ping()
        async with asyncio.timeout(10):
            while not changes:  # noqa: ASYNC110 - delivered by the client's event task
                await asyncio.sleep(0.01)
    assert changes[0].fields["address"].startswith("127.0.0.1:")
    assert changes[0].fields["previous"] == "Unknown"
    assert changes[0].message.startswith(f"{changes[0].fields['address']} is now ")


async def test_metrics_count_every_operation(client: bsonic.Client, collection: bsonic.Collection) -> None:
    client.reset_metrics()
    await collection.insert_many([{"n": n} for n in range(5)])
    await collection.find({}, batch_size=2).to_list()
    with pytest.raises(bsonic.DuplicateKeyError):
        await collection.insert_one({"_id": (await collection.find_one({}) or {})["_id"]})
    metrics = client.metrics()
    assert metrics.operations["insert_many"].calls == 1
    assert metrics.operations["find"].calls == 1
    assert metrics.operations["get_more"].calls == 2
    assert metrics.operations["insert_one"].errors == 1
    assert metrics.in_flight == 0
    assert sum(metrics.operations["find"].latency_buckets) == 1
    assert metrics.operations["find"].average_latency > 0
