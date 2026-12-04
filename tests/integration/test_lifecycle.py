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

        print(asyncio.run(ping(inherited)), flush=True)
        pid = os.fork()
        if pid == 0:
            try:
                asyncio.run(ping(inherited))
            except bsonic.ShutdownError as error:
                print("ShutdownError", "fork()" in str(error), flush=True)
            print(asyncio.run(ping(bsonic.Client(uri))), flush=True)
            print("new ids", bsonic.ObjectId().binary[4:9] != before.binary[4:9], flush=True)
            os._exit(0)
        _, status = os.waitpid(pid, 0)
        print("child exit", os.waitstatus_to_exitcode(status))
        print(asyncio.run(ping(inherited)))
        """,
        mongodb_uri,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.split("\n")[:-1] == [
        "pinged",
        "ShutdownError True",
        "pinged",
        "new ids True",
        "child exit 0",
        "pinged",
    ]


def test_one_client_serves_several_event_loops_and_threads(mongodb_uri: str) -> None:
    client = bsonic.Client(mongodb_uri)
    results: dict[int, int] = {}

    async def work(number: int) -> int:
        collection = client["bsonic_loops"][f"items_{number}"]
        await collection.insert_many([{"n": n} for n in range(50)])
        found = len(await collection.find({}, batch_size=7).to_list())
        await collection.drop()
        return found

    def run(number: int) -> None:
        results[number] = asyncio.run(work(number))

    threads = [threading.Thread(target=run, args=(number,)) for number in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert results == dict.fromkeys(range(4), 50)
    asyncio.run(client.close())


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
