# NNNN: The event loop drives the runtime: a command's I/O runs on the loop's thread

Status: **Proposed**, not accepted. A draft from the wake-up spike ([README](README.md)) for Carl
Oscar Aaro to decide on ([#241](https://github.com/kalaspuff/bsonic/issues/241)): it changes the concurrency model of
[docs/architecture.md](../../docs/architecture.md) and amends
[ADR 0004](../../docs/adr/0004-asyncio-bridge.md). Once accepted, it moves to `docs/adr/` with the
next number.

## Context

Every command crosses from the asyncio event loop's thread to the Tokio runtime's worker and back
([ADR 0004](../../docs/adr/0004-asyncio-bridge.md)). A command made alone wakes a sleeping thread
three times: the loop wakes the worker (Tokio's eventfd), the reply wakes the worker (its
`epoll_pwait`), and the worker wakes the loop (the port's pipe). On the benchmark's VM a
`find_one` by `_id` costs 82.5 µs of client CPU: 34.5 µs on the loop's thread and 48.8 µs on the
worker. Confined to one CPU, the same call costs 65.5 µs: about a fifth of a command's CPU is
waking threads on another, idle CPU, and cold caches after each wake-up. PyMongo's async client
does all of a command's work on the loop's thread, and sleeps once per command, for the reply.

Within the current design, nothing that the spike tried removes a wake-up for less CPU than it
costs ([#138](https://github.com/kalaspuff/bsonic/issues/138) removed the avoidable ones): a
worker that spins for the next call costs 23 to 33 µs more per command, a current-thread runtime
on a thread of its own saves nothing repeatable for a command made alone, outcomes are already
batched, and the driver's own tasks wake no other thread with one worker. Sending the command from
the loop's thread and leaving the reply to the worker saves nothing either: the connection's
checkout is a message to the pool's worker task, which runs on the runtime.

The spike's prototype, a current-thread runtime that the event loop drives, cost less CPU than
main in each of 5 pairs of runs that took turns (`--profile dist`, Python 3.15, MongoDB 9.0.8):

| call | main | loop-driven | change |
| --- | ---: | ---: | ---: |
| `find_one` by `_id` | 84.6 µs | 59.8 µs | −29% (−18 to −33 µs per pair) |
| `insert_one` | 77.6 µs | 53.0 µs | −32% |
| find 100 | 243 µs | 225 µs | −8% |
| find 10,000 | 18.9 ms | 19.8 ms | +5% |
| 200 `find_one` at once, per call | 32.1 µs | 23.2 µs | −29% |

The time per call of a command made alone falls by about 27% (148 → 108 µs for `find_one`);
200 calls at once take 4% longer on asyncio and 4% less on uvloop, since the loop's thread now
does the driver's work that a worker did beside it. `scripts/benchmark.py` agrees (3 runs of each
wheel taking turns): a get by id costs 22 to 25% less CPU, an insert of one 22 to 27% less, a find
of 100 up to 6% less, finds of 10,000 and 100,000 about 1.5% more, and an insert of 1,000 the same;
the README has its rows and those of `scripts/benchmark_odms.py`.

## Decision (proposed)

On Unix, while the GIL is enabled, bsonic's runtime is a current-thread Tokio runtime that the
event loops drive:

1. **Turns on the loop's thread.** Each event loop that makes calls watches the runtime's I/O
   driver (its epoll or kqueue descriptor, with `loop.add_reader`). A call made while its loop has
   no other call in flight spawns its task and turns the runtime at once: the command is sent
   before the call returns its future. Calls made while others are in flight are spawned together
   by one turn later in the same iteration of the loop (`loop.call_soon`). When the descriptor is
   readable, the loop turns the runtime and then builds the outcomes of its calls that finished,
   in the same callback: no pipe and no other thread. A turn runs every task that is ready and
   polls the driver without blocking, until a poll finds nothing new.
2. **A thread drives it while no loop does.** The runtime's thread (`bsonic-worker`) drives the
   runtime whenever no event loop watches it: before the first loop makes a call, after the last
   one closes or its thread exits, and between `asyncio.run()` calls. Writes that finish detached
   ([ADR 0021](../../docs/adr/0021-unknown-write-outcomes.md)), cursors killed in the background,
   the driver's monitors and its pools go on then as they do now. The runtime passes between the
   thread and the loops only at those moments, for a wake-up each.
3. **Timers on a tick.** Tokio does not say when its next timer is due, so each loop that watches
   the runtime turns it on a tick of its own: every few milliseconds while it has calls in flight,
   and every 100 ms or so while it has none (the driver's pool maintenance runs every 500 ms, its
   heartbeats every 10 s).
4. **The threaded runtime elsewhere.** Free-threaded Python without the GIL keeps today's runtime
   with 2 to 4 workers (its loops run in parallel, and would take turns on one runtime), and so do
   Windows (the proactor loop has no `add_reader`, and the I/O driver's completion port is not a
   descriptor that a selector watches) and processes that set `BSONIC_RUNTIME=threaded`, which want
   a command's driver work on another CPU than their loop's.
5. **Nothing a turn runs enters Python.** A turn runs Rust only, on the loop's thread with the GIL
   held (releasing it costs about 2 µs per command). A call that Python code makes during a turn
   (a finalizer run as a task drops a Python object) spawns its task for the next turn instead of
   turning the runtime inside the turn.

## Consequences

* A command made alone costs about 25 µs less client CPU (−29% for `find_one`, −32% for
  `insert_one` on the benchmark's VM), and its round trip about 40 µs less time. Calls in flight
  together cost 29% less CPU each.
* A large read costs about 5% more CPU, the driver now reading the reply's megabytes on the loop's
  thread; the loop's thread does all of a command's work, so a process whose loop is its
  bottleneck and that has a spare CPU runs fewer commands per second than with a worker beside
  it. `BSONIC_RUNTIME=threaded` gives that back.
* Tokio's timers fire up to a tick late: the client's `timeout`, the server selection timeout and
  the driver's own timeouts. The prototype's 10 ms tick fired a 100 ms timeout after 123 ms
  (103 ms on main), and cost an idle process 8.7 ms of CPU per second (0.5 ms on main); the tick's
  lengths trade one against the other.
* While the event loop is blocked (synchronous code, a long step), the driver's monitors and pools
  wait with it, not only its calls, as PyMongo's async client's monitors (asyncio tasks of its
  loop) do. A block longer than the monitor's timeouts may mark a server unknown as the loop
  resumes.
* Several event loops in one process (threads) each watch the same descriptor: an I/O event wakes
  each of them, and the one that turns the runtime runs the others' tasks and wakes them through
  their pipes. With the GIL, the loops took turns anyway; such processes pay more wake-ups than
  now.
* Two runtimes to keep and test: loop-driven (Unix with the GIL) and threaded (free-threaded
  Python, Windows, `BSONIC_RUNTIME=threaded`). CI runs both already (its 3.15t and Windows jobs).
* Ending a turn exactly needs the I/O driver's count of readiness events, which Tokio has only
  under `--cfg tokio_unstable` (an API that may change in any release), or a waker of bsonic's
  around every task the core spawns. Finding the driver's descriptor needs Tokio to expose it, or
  `/proc` (Linux) as the prototype did.
* Fork safety stays as it is (invariant 9): a child builds its own runtime, and never polls the
  parent's descriptor, which it shares with the parent.

## What building it takes

Stacked pull requests, each passing CI: (1) the runtime's flavor behind a setting, with the
loop-driven turn, the outcomes built after the turn, and the batched spawns; (2) the thread that
drives the runtime while no loop does, and its hand-offs, with tests of detached writes, cursors
and monitors while no loop runs; (3) the ticks and their lengths, measured for timer precision
and idle CPU; (4) several loops, uvloop, fork and cancellation tests on both runtimes; (5) the
default, the docs (architecture, ADR 0004, the deployment and performance guides) and the
benchmarks. The open questions to decide first:

* Is about 25 µs of client CPU per command (a quarter of it) worth a runtime that bsonic drives
  itself, with the consequences above?
* Loop-driven by default (with `BSONIC_RUNTIME=threaded` to opt out), or as an opt-in first?
* `--cfg tokio_unstable` in the published wheels, or a waker of bsonic's around every task?
* How late may timers fire, against how much CPU an idle process may spend on ticks?
