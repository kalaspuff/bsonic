"""The asyncio bridge (``crates/bsonic-py/src/runtime.rs``): how native calls resolve on event loops.

Native calls run on the runtime's threads and are delivered through the loop's port (a pipe
the loop watches, or ``call_soon_threadsafe`` for loops without ``add_reader``). These tests need
no server: they wait for events (``wait_events``) and for a server that does not exist.
"""

from __future__ import annotations

import asyncio
import gc
import os
import sys
import threading
import time
import weakref
from collections.abc import Callable
from typing import Any

import pytest

import bsonic
from bsonic._core import CoreClient

#: Nothing listens on port 1: connections are refused at once.
UNREACHABLE = "mongodb://127.0.0.1:1/"


def uvloop_factory() -> Callable[[], asyncio.AbstractEventLoop]:
    uvloop = pytest.importorskip("uvloop")
    return uvloop.new_event_loop


@pytest.fixture(params=["asyncio", "uvloop"])
def new_loop(request: pytest.FixtureRequest) -> Callable[[], asyncio.AbstractEventLoop]:
    """Creates event loops of each kind the bridge is tested on."""
    return asyncio.new_event_loop if request.param == "asyncio" else uvloop_factory()


async def wait_until(condition: Callable[[], bool], timeout: float = 10.0) -> None:
    async with asyncio.timeout(timeout):
        while not condition():  # noqa: ASYNC110 - polls client metrics (there is no event)
            await asyncio.sleep(0.001)


async def core_client(**config: Any) -> CoreClient:
    return await CoreClient.connect({"uri": UNREACHABLE, "server_selection_timeout": 0.05, **config})


async def ping(core: CoreClient) -> None:
    await core.ping()


async def scenario() -> list[Any]:
    """Calls that finish on the runtime's threads: three waits at once, then a failing ping."""
    core = await core_client()
    waited = await asyncio.gather(*(core.wait_events(0.01) for _ in range(3)))
    try:
        await core.ping()
    except bsonic.ServerSelectionError as error:
        failed = type(error).__name__
    else:
        failed = "no error"
    await core.close()
    return [*waited, failed]


EXPECTED = [False, False, False, "ServerSelectionError"]


async def test_async_tests_run_on_the_selected_event_loop() -> None:
    loop = asyncio.get_running_loop()
    if os.environ.get("BSONIC_TEST_EVENT_LOOP") == "uvloop":
        import uvloop

        assert isinstance(loop, uvloop.Loop)
    else:
        assert type(loop).__module__.startswith("asyncio")


async def test_calls_resolve_on_their_loop() -> None:
    assert await scenario() == EXPECTED


async def test_cancelling_a_call_drops_its_work() -> None:
    core = await core_client(server_selection_timeout=60.0)
    task = asyncio.get_running_loop().create_task(ping(core))
    await wait_until(lambda: core.metrics()["in_flight"] == 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await wait_until(lambda: core.metrics()["in_flight"] == 0)
    await core.close()


async def test_calls_after_close_are_refused() -> None:
    core = await core_client()
    await core.close()
    assert core.closed
    with pytest.raises(bsonic.ShutdownError, match="closed"):
        await core.ping()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads the names of the threads from /proc")
@pytest.mark.parametrize("setting", [None, "3"])
def test_the_runtime_has_one_worker_while_the_gil_is_enabled(setting: str | None) -> None:
    """With the GIL, the runtime has one worker thread: with more, Tokio wakes another idle worker
    for each call that comes from an event loop, which cost every command 6 to 10 µs of CPU (#138).
    Free-threaded Python without the GIL gets the number of CPUs, from 2 to 4; ``BSONIC_WORKER_THREADS``
    sets the number."""
    import subprocess
    import textwrap

    source = """
        import asyncio, os, sys, time
        from bsonic import _core

        async def first_call():  # starts the runtime
            await _core.cancelled_writes_ended()

        def workers():
            names = []
            for task in os.listdir("/proc/self/task"):
                try:
                    with open(f"/proc/self/task/{task}/comm") as file:
                        names.append(file.read().strip())
                except FileNotFoundError:  # a thread that ended
                    pass
            return names.count("bsonic-worker")

        asyncio.run(first_call())
        gil = getattr(sys, "_is_gil_enabled", lambda: True)()
        expected = int(os.environ.get("BSONIC_WORKER_THREADS") or (1 if gil else 2))
        # A thread takes its name once it runs: wait for the expected ones, and a little for more.
        deadline = time.monotonic() + 30
        while workers() < expected and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(0.2)
        print(gil, workers())
    """
    env = {name: value for name, value in os.environ.items() if name != "BSONIC_WORKER_THREADS"}
    if setting is not None:
        env["BSONIC_WORKER_THREADS"] = setting
    completed = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(source)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    gil, workers = completed.stdout.split()
    if setting is not None:
        assert int(workers) == int(setting)
    elif gil == "True":
        assert int(workers) == 1
    else:
        assert 2 <= int(workers) <= 4


def test_loops_without_add_reader_are_woken_threadsafe() -> None:
    class NoReaders(asyncio.SelectorEventLoop):  # like the Windows proactor loop
        def add_reader(self, *args: Any, **kwargs: Any) -> None:
            raise NotImplementedError

    loop = NoReaders()
    try:
        assert loop.run_until_complete(scenario()) == EXPECTED
    finally:
        loop.close()


def test_each_thread_and_loop_gets_its_own_results(new_loop: Callable[[], asyncio.AbstractEventLoop]) -> None:
    results: dict[int, Any] = {}

    def run(number: int) -> None:
        results[number] = asyncio.run(scenario(), loop_factory=new_loop)

    threads = [threading.Thread(target=run, args=(number,)) for number in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert results == dict.fromkeys(range(4), EXPECTED)


def test_threads_registering_loops_at_once(new_loop: Callable[[], asyncio.AbstractEventLoop]) -> None:
    """A thread's first call on a new loop goes over the registered loops (to release the closed
    ones) while other threads register theirs."""

    async def call() -> None:
        core = await core_client()
        await core.wait_events(0.001)
        await core.close()

    closed: list[asyncio.AbstractEventLoop] = []  # stay registered while referenced
    errors: list[BaseException] = []

    def run() -> None:
        for _ in range(15):
            loop = new_loop()
            try:
                loop.run_until_complete(call())
            except BaseException as error:
                errors.append(error)
            finally:
                loop.close()
            closed.append(loop)

    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)  # switch threads often, inside the registry's iteration too
    try:
        threads = [threading.Thread(target=run) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
    finally:
        sys.setswitchinterval(interval)
    assert errors == []
    assert len(closed) == 90


def test_a_closed_loop_does_not_keep_its_pending_calls(new_loop: Callable[[], asyncio.AbstractEventLoop]) -> None:
    async def start() -> asyncio.Task[Any]:
        core = await core_client(server_selection_timeout=60.0)
        task = asyncio.get_running_loop().create_task(ping(core))
        await wait_until(lambda: core.metrics()["in_flight"] == 1)
        return task

    loop = new_loop()
    loop.set_exception_handler(lambda _loop, _context: None)  # "Task was destroyed but it is pending!"
    task = loop.run_until_complete(start())
    loop.close()  # the call is still pending: nobody cancelled its task
    closed = weakref.ref(loop)
    del loop, task
    # A new loop: its port releases the closed loop's calls.
    assert asyncio.run(scenario(), loop_factory=new_loop) == EXPECTED
    gc.collect()
    assert closed() is None


def _open_descriptors() -> int:
    for directory in ("/proc/self/fd", "/dev/fd"):
        if os.path.isdir(directory):
            return len(os.listdir(directory))
    pytest.skip("cannot count the open file descriptors here")


def _settled_descriptors(since: int) -> int:
    """The open file descriptors, once those the clients' connection attempts held have closed.

    A client closed on a loop may leave the driver closing a socket on the runtime for a moment:
    it waits up to 5 s for the count to come down to ``since``.
    """
    for _ in range(500):
        count = _open_descriptors()
        if count <= since:
            return count
        time.sleep(0.01)
    return _open_descriptors()


@pytest.mark.skipif(sys.platform == "win32", reason="the proactor loop is woken threadsafe, without a pipe")
def test_closed_loops_that_stay_alive_keep_no_pipes(new_loop: Callable[[], asyncio.AbstractEventLoop]) -> None:
    # A framework may keep a reference to every loop it ran (a test client may run one per
    # test): each such loop must not keep its port's pipe open, which closes as the loop closes and
    # lets go of its reader.
    async def call() -> None:
        core = await core_client()
        await core.wait_events(0.001)
        await core.close()

    class NoReaders(asyncio.SelectorEventLoop):  # woken threadsafe: its port has no pipe
        def add_reader(self, *args: Any, **kwargs: Any) -> None:
            raise NotImplementedError

    kept: list[asyncio.AbstractEventLoop] = []
    warm = NoReaders()  # the runtime's and the driver's descriptors, without a pipe left open
    warm.run_until_complete(call())
    warm.close()
    new_loop().close()  # what the loop's implementation opens once per process (libuv's signal pipe)
    before = _open_descriptors()
    for _ in range(30):
        loop = new_loop()
        loop.run_until_complete(call())
        loop.close()
        kept.append(loop)
    assert _settled_descriptors(before) - before <= 0, "every closed loop's pair is closed, the last one's too"
    assert asyncio.run(scenario(), loop_factory=new_loop) == EXPECTED, "a new loop still works"
    assert _settled_descriptors(before) - before <= 0


def test_uvloop() -> None:
    uvloop = pytest.importorskip("uvloop")
    assert uvloop.run(scenario()) == EXPECTED


@pytest.mark.skipif(sys.platform == "win32", reason="the proactor loop is woken threadsafe, without a pipe")
def test_a_loop_closing_on_its_thread_keeps_its_pipe_while_another_thread_registers() -> None:
    """A loop says it is closed as its close() starts (uvloop, before it stops polling): another
    thread that registers a loop then must not close the pipe the closing loop still watches (#65)."""
    closing = threading.Event()
    registered = threading.Event()

    class SlowClose(asyncio.SelectorEventLoop):
        """Says it is closed, then waits for another thread to register a loop, before it closes."""

        def __init__(self) -> None:
            super().__init__()
            self.closing = False
            self.watched: list[tuple[int, int, int]] = []  # (fd, device, inode) of its readers

        def is_closed(self) -> bool:
            return self.closing or super().is_closed()

        def close(self) -> None:
            selector = self._selector  # type: ignore[attr-defined]
            fds = [key.fd for key in selector.get_map().values() if key.fd != self._ssock.fileno()]  # type: ignore[attr-defined]
            self.watched = [(fd, os.fstat(fd).st_dev, os.fstat(fd).st_ino) for fd in fds]
            self.closing = True
            closing.set()
            assert registered.wait(30)
            for fd, device, inode in self.watched:  # still the pipes it watches
                stat = os.fstat(fd)
                assert (stat.st_dev, stat.st_ino) == (device, inode), "another thread closed a watched pipe"
            self.closing = False  # else close() returns at once
            super().close()

    errors: list[BaseException] = []

    def closing_thread() -> None:
        loop = SlowClose()
        try:
            loop.run_until_complete(scenario())
            loop.close()
        except BaseException as error:
            errors.append(error)
            closing.set()

    thread = threading.Thread(target=closing_thread)
    thread.start()
    assert closing.wait(30)
    try:
        assert asyncio.run(scenario()) == EXPECTED  # registers this thread's loop meanwhile
    finally:
        registered.set()
        thread.join(timeout=60)
    assert errors == []


def test_another_threads_closed_loop_is_released_once_that_thread_exited(
    new_loop: Callable[[], asyncio.AbstractEventLoop],
) -> None:
    """The pending calls of a closed loop are released by the thread that ran it, or after it exited:
    freeing them may run its tasks' coroutines, which may call the loop while its thread closes it."""

    async def start() -> asyncio.Task[Any]:
        core = await core_client(server_selection_timeout=60.0)
        task = asyncio.get_running_loop().create_task(ping(core))
        await wait_until(lambda: core.metrics()["in_flight"] == 1)
        return task

    closed: list[weakref.ref[asyncio.AbstractEventLoop]] = []
    leave = threading.Event()

    def run() -> None:
        loop = new_loop()
        loop.set_exception_handler(lambda _loop, _context: None)  # "Task was destroyed but it is pending!"
        task = loop.run_until_complete(start())
        loop.close()  # the call is still pending: nobody cancelled its task
        closed.append(weakref.ref(loop))
        del loop, task
        leave.wait(30)

    thread = threading.Thread(target=run)
    thread.start()
    try:

        async def registered() -> bool:
            await asyncio.wait_for(wait_until(lambda: bool(closed)), 30)
            return True

        assert asyncio.run(registered(), loop_factory=new_loop)
        assert asyncio.run(scenario(), loop_factory=new_loop) == EXPECTED
        gc.collect()
        assert closed[0]() is not None, "its thread runs: another thread does not release it"
    finally:
        leave.set()
        thread.join(timeout=60)
    for _ in range(50):  # the thread's marker is dropped as it exits, a moment after join() returns
        assert asyncio.run(scenario(), loop_factory=new_loop) == EXPECTED  # released now
        gc.collect()
        if closed[0]() is None:
            break
    assert closed[0]() is None


def test_loops_closing_while_other_threads_register(new_loop: Callable[[], asyncio.AbstractEventLoop]) -> None:
    """Threads that each run and close loop after loop, while the others register theirs (#65: a
    crash of uvloop's close() on free-threaded Python)."""
    errors: list[BaseException] = []

    def run() -> None:
        for _ in range(20):
            try:
                assert asyncio.run(scenario(), loop_factory=new_loop) == EXPECTED
            except BaseException as error:
                errors.append(error)

    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        threads = [threading.Thread(target=run) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=120)
    finally:
        sys.setswitchinterval(interval)
    assert errors == []


#: The start of the programs that fork: ``wait_for_child(pid)`` waits for a child for 10 s at most.
#: A child stuck where Python cannot interrupt it (a lock taken in fork()'s own hooks, which run
#: before ``os.fork()`` returns) prints the Python stack of each of its threads when the wait ends.
FORKING = """
import asyncio, faulthandler, os, selectors, signal, sys, time, warnings

warnings.simplefilter("ignore", DeprecationWarning)  # fork() with threads
faulthandler.register(signal.SIGUSR1, all_threads=True)  # inherited by the children

# The first new event loop of a process makes asyncio's event loop policy under a lock (held while
# it imports the policy's class): make it now, before any thread starts, so that no fork() lands in
# that window and leaves a child where the policy is not made and the lock is held by no one alive.
asyncio.new_event_loop().close()


# A lock that a thread of the parent held at fork() stays held in the child for good, and on
# free-threaded Python every object has one: a thread that waits for an object's lock past 1 ms is
# handed it as the lock is released, and a fork() before it wakes leaves the child an object locked
# by a thread it does not have (a child forked while 16 threads look up a set hangs on it about once
# in 30 forks on 3.14t). asyncio.run(), ensure_future() and wait() look up every coroutine or task
# they take in asyncio's set of coroutine types (#586): run(coro) runs the exact coroutine of an
# `async def` on a new loop, through the C task's own check, which never looks it up.
#
# The loop polls with poll(), not kqueue: CPython's select module registers every kqueue it makes
# or closes (macOS, the BSDs) under a lock of the module object, so a child forked while a thread
# made or closed an event loop could find that lock held for good and hang making its own (#612,
# free-threaded 3.15t on macOS: the child stopped in select.kqueue()). poll() takes no lock.
def run(coro):
    if hasattr(selectors, "PollSelector"):
        loop = asyncio.SelectorEventLoop(selectors.PollSelector())
    else:
        loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(loop.create_task(coro))
    finally:
        loop.close()


def wait_for_child(pid, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        done, status = os.waitpid(pid, os.WNOHANG)
        if done:
            return os.waitstatus_to_exitcode(status)
        time.sleep(0.005)
    os.kill(pid, signal.SIGUSR1)  # the child's stack, on stderr
    time.sleep(1.0)
    os.kill(pid, signal.SIGKILL)
    os.waitpid(pid, 0)
    sys.exit(f"the child {pid} hung for {timeout} s; its stack is above")
"""


def run_forking(source: str) -> list[str]:
    """Runs a program that forks (after :data:`FORKING`) in a fresh interpreter: its lines of output."""
    import subprocess
    import textwrap

    completed = subprocess.run(
        [sys.executable, "-c", FORKING + textwrap.dedent(source)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout.split("\n")[:-1]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork()")
def test_a_forked_child_never_waits_for_the_parents_cancelled_writes() -> None:
    """A write the parent finishes detached at fork() never ends in the child: the child forgets it."""
    source = """
        import asyncio
        from bsonic import _core
        from bsonic.testing import MemoryStore, memory_client

        store = MemoryStore()
        store.inject_fault(commands=["insert"], latency=5.0)

        async def cancel_a_held_insert():
            client = memory_client(store=store)
            task = asyncio.ensure_future(client["db"]["items"].insert_one({"_id": 1}))
            while store.pending_faults:
                await asyncio.sleep(0.005)
            task.cancel()
            await asyncio.wait((task,))

        async def ended():
            async with asyncio.timeout(2):
                await _core.cancelled_writes_ended()
            return "ended"

        asyncio.run(cancel_a_held_insert())  # the insert goes on detached, for 5 s
        pid = os.fork()
        if pid == 0:
            print("child", asyncio.run(ended()), flush=True)
            os._exit(0)
        print("child exit", wait_for_child(pid), flush=True)
    """
    assert run_forking(source) == ["child ended", "child exit 0"]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork()")
def test_a_child_forked_while_another_thread_makes_the_first_call_starts() -> None:
    """The bridge's registry of event loops is made on the first call, by Python code (a
    ``WeakKeyDictionary``), which lets other threads run midway: a fork() then left it marked as
    being made in the child, whose first call waited for it forever. The child makes its own."""
    source = """
        import asyncio, threading, weakref
        from bsonic import _core

        making = threading.Event()

        class Registry(weakref.WeakKeyDictionary):
            def __init__(self):
                making.set()
                time.sleep(0.5)  # fork() comes now, while the first call makes the registry
                super().__init__()

        weakref.WeakKeyDictionary = Registry

        async def first_call():
            async with asyncio.timeout(2):
                await _core.cancelled_writes_ended()
            return "ended"

        results = []
        thread = threading.Thread(target=lambda: results.append(asyncio.run(first_call())))
        thread.start()
        making.wait()
        pid = os.fork()
        if pid == 0:
            print("child", asyncio.run(first_call()), flush=True)
            os._exit(0)
        print("child exit", wait_for_child(pid), flush=True)
        thread.join()
        print("thread", *results, flush=True)
    """
    assert run_forking(source) == ["child ended", "child exit 0", "thread ended"]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork()")
def test_a_child_forked_while_another_thread_registers_a_codec_registers_its_own() -> None:
    """``register_codec()`` holds the registry's lock (and the schema builds') while it walks the model
    classes: a fork() then left it held in the child, whose first registration waited forever. The locks
    are taken before fork() and released on both sides."""
    source = """
        import threading
        import bsonic
        from bsonic import codecs

        class Millis: pass
        class Other: pass
        class MillisCodec(bsonic.Codec[Millis]): pass
        class OtherCodec(bsonic.Codec[Other]): pass

        walking = threading.Event()
        found = codecs._resolved_elsewhere

        def slow(cls):  # stands for walking many model classes
            walking.set()
            time.sleep(0.5)
            return found(cls)

        codecs._resolved_elsewhere = slow
        thread = threading.Thread(target=bsonic.register_codec, args=(Millis, MillisCodec()))
        thread.start()
        walking.wait()
        pid = os.fork()
        if pid == 0:
            codecs._resolved_elsewhere = found
            bsonic.register_codec(Other, OtherCodec())
            print("child registered", flush=True)
            os._exit(0)
        print("child exit", wait_for_child(pid), flush=True)
        thread.join()
        print("thread registered", Millis in codecs._registered, flush=True)
    """
    assert run_forking(source) == ["child registered", "child exit 0", "thread registered True"]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork()")
def test_children_forked_while_cancelled_writes_end_start() -> None:
    """Children forked while the runtime's threads end cancelled writes all start: none waits for a
    lock that one of those threads held at fork() (the trackers of cancelled calls and detached
    writes, which a child that reset them by locking them hung on about once in 100 forks here)."""
    source = """
        import asyncio, threading
        from bsonic import _core
        from bsonic.testing import MemoryStore, memory_client

        store = MemoryStore()
        store.inject_fault(commands=["insert"], latency=0.003, times=None)
        stop = threading.Event()

        # The threads and the children share no object of asyncio's (see run()), only bsonic's.
        async def cancel_writes():
            items = memory_client(store=store)["db"][f"items{threading.get_ident()}"]
            loop, sent = asyncio.get_running_loop(), 0
            while not stop.is_set():
                tasks = [loop.create_task(items.insert_one({"_id": sent + i})) for i in range(64)]
                sent += len(tasks)
                await asyncio.sleep(0.001)  # sent, held: cancelled, they go on detached
                for task in tasks:
                    task.cancel()
                for task in tasks:
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass

        async def ended():
            async with asyncio.timeout(2):
                await _core.cancelled_writes_ended()

        threads = [threading.Thread(target=run, args=(cancel_writes(),)) for _ in range(2)]
        for thread in threads:
            thread.start()
        try:
            # 200 forks, or fewer on a slow machine (at least 50): it keeps every CPU busy meanwhile.
            forks, deadline = 0, time.monotonic() + 4.0
            while forks < 200 and (forks < 50 or time.monotonic() < deadline):
                forks += 1
                pid = os.fork()
                if pid == 0:
                    run(ended())
                    os._exit(0)
                assert wait_for_child(pid) == 0
        finally:
            stop.set()
            for thread in threads:
                thread.join()
        print("started", flush=True)
    """
    assert run_forking(source) == ["started"]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork()")
def test_children_forked_while_threads_register_event_loops_start() -> None:
    """Children forked while other threads register their event loops all start: the registry of
    event loops is a Python object, which each registration locks, and on free-threaded Python a
    fork() could leave it locked (#586: 89 of 2,000 children hung on their first call, on 3.14t
    with 16 threads). A child has a registry of its own."""
    source = """
        import asyncio, threading
        from bsonic import _core

        stop = threading.Event()

        async def ended():
            async with asyncio.timeout(2):
                await _core.cancelled_writes_ended()

        def register():
            while not stop.is_set():
                run(ended())  # a new event loop, registered by its first call

        threads = [threading.Thread(target=register) for _ in range(16)]
        for thread in threads:
            thread.start()
        try:
            # 200 forks, or fewer on a slow machine (at least 50), as above.
            forks, deadline = 0, time.monotonic() + 4.0
            while forks < 200 and (forks < 50 or time.monotonic() < deadline):
                forks += 1
                pid = os.fork()
                if pid == 0:
                    run(ended())
                    os._exit(0)
                assert wait_for_child(pid) == 0
        finally:
            stop.set()
            for thread in threads:
                thread.join()
        print("started", flush=True)
    """
    assert run_forking(source) == ["started"]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork()")
def test_a_client_used_before_fork_refuses_in_the_child_and_one_never_used_connects() -> None:
    """What the deployment guide says of servers that fork (#604): a client connects on its first
    use, so the parent's use of it is what the child refuses."""
    source = """
        import bsonic

        never = bsonic.Client("mongodb://127.0.0.1:9/", server_selection_timeout=0.2)
        used = bsonic.Client("mongodb://127.0.0.1:9/", server_selection_timeout=0.2)


        async def connect():
            await used.__aenter__()  # connects (no server needed)


        run(connect())


        async def child():
            for name, client in (("never", never), ("used", used)):
                try:
                    await client.ping()
                except bsonic.ShutdownError as error:
                    print(name, error, flush=True)
                except bsonic.ServerSelectionError:
                    print(name, "connects in the child", flush=True)


        pid = os.fork()
        if pid == 0:
            run(child())
            os._exit(0)
        print("child exit", wait_for_child(pid), flush=True)
        run(used.close())
    """
    assert run_forking(source) == [
        "never connects in the child",
        "used this bsonic client was used before fork() (it connected in the parent process); "
        "create a new Client in the child process",
        "child exit 0",
    ]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork()")
def test_a_memory_store_made_before_fork_refuses_in_the_child() -> None:
    """A thread of the parent may have been running a command on the store (holding its locks) at
    fork(): the child refuses the store, which it would otherwise wait for forever, and makes its own."""
    source = """
        import asyncio
        import bsonic
        from bsonic.testing import MemoryStore, memory_client

        store = MemoryStore()
        asyncio.run(memory_client(store=store)["db"]["items"].insert_one({"_id": 1}))

        async def refused():
            try:
                await memory_client(store=store)["db"]["items"].find_one({})
            except bsonic.ShutdownError as error:
                print(error, flush=True)
            for use in (lambda: store.pending_faults, store.reset, store.clear_faults, store.purge_expired):
                try:
                    use()
                except bsonic.ShutdownError:
                    print("refused", flush=True)
            print(repr(store), flush=True)  # what it is: no lock
            client = memory_client()  # a store of its own
            await client["db"]["items"].insert_one({"_id": 2})
            print("own store", await client["db"]["items"].count_documents({}), flush=True)

        pid = os.fork()
        if pid == 0:
            asyncio.run(refused())
            os._exit(0)
        print("child exit", wait_for_child(pid), flush=True)
        print("parent", asyncio.run(memory_client(store=store)["db"]["items"].count_documents({})), flush=True)
    """
    assert run_forking(source) == [
        "this MemoryStore was created before fork(); create a new MemoryStore in the child process",
        *["refused"] * 4,
        "<bsonic.testing.MemoryStore MongoDB 8.0 replica_set>",
        "own store 1",
        "child exit 0",
        "parent 1",
    ]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork()")
def test_a_child_forked_while_other_threads_encode_a_dict_can_use_it() -> None:
    """A dict that another thread is encoding at fork() is not left locked in the child.

    Free-threaded builds held a critical section on the dict for the whole of its encoding, which
    the child inherited held. (CPython leaves any lock on an object that another thread holds at
    fork() locked in the child, even for a moment, as a copy of a dict's items takes it: the dict
    here has few keys and long values, so that the copy is short and the encoding long.)
    """
    source = """
        import threading
        from bsonic import _core

        shared = {f"k{index}": list(range(50_000)) for index in range(4)}
        stop = threading.Event()

        def encode():
            while not stop.is_set():
                _core.encode(shared)

        threads = [threading.Thread(target=encode) for _ in range(3)]
        for thread in threads:
            thread.start()
        try:
            for _ in range(5):
                time.sleep(0.01)
                pid = os.fork()
                if pid == 0:
                    shared["x"] = 1
                    os._exit(0)
                assert wait_for_child(pid) == 0
        finally:
            stop.set()
            for thread in threads:
                thread.join()
        print("forked")
    """
    assert run_forking(source) == ["forked"]
