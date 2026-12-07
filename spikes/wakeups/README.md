# Wake-up spike: where a command's client CPU goes between threads

A prototype that measured whether a command can avoid the cross-thread wake-ups that are the
largest part of its client CPU ([#138](https://github.com/kalaspuff/bsonic/issues/138)): every
command crosses from the asyncio event loop's thread to the Tokio runtime's thread and back. The
findings are below; the proposal that follows from them is in
[ADR-draft-loop-driven-runtime.md](ADR-draft-loop-driven-runtime.md), and the decision it asks for
in [#241](https://github.com/kalaspuff/bsonic/issues/241).

It is not production code and stays out of the build, the linters and CI: the runtime patch
reaches into `/proc` for Tokio's epoll descriptor, needs `--cfg tokio_unstable`, drives Tokio's
timers with a 10 ms tick, and handles neither a second event loop's wake-ups efficiently nor a
loop that stops.

## What is in it

| Path | What |
| --- | --- |
| `loop-driven-runtime.patch` | A patch of `crates/bsonic-py/src/runtime.rs` (main at 3a747f3) that picks how the runtime is driven from `BSONIC_SPIKE_MODE`: unset, as main (a multi-thread runtime with one worker); `spin:N`, the same with a worker that spins up to N µs for the next call after it finishes one; `current`, a current-thread runtime on a thread of its own; `loop`, a current-thread runtime driven by the event loop's thread. `BSONIC_SPIKE_BATCH=1` spawns the calls a loop makes while others are in flight in one turn per loop iteration; `BSONIC_SPIKE_DETACH=1` releases the GIL while a turn runs. |
| `bench_calls.py` | Client CPU and time per call of `find_one` by `_id`, `insert_one`, a find of 100 and of 10,000 documents, and 200 `find_one` calls at once, with the split between the loop's thread and the others and the context switches of each. |
| `run_matrix.sh`, `summarize.py` | Runs `bench_calls.py` for each configuration, the configurations taking turns, and prints medians with their ranges. |
| `run_benchmarks.sh` | `scripts/benchmark.py` and `scripts/benchmark_odms.py` on main's wheel and on the prototype in loop mode, taking turns. |
| `trace_calls.py`, `count_syscalls.py` | A fixed number of calls between two markers for `strace -f`, and the system calls per call by thread. |
| `check_loop_mode.py` | What loop mode keeps and breaks: uvloop, cancelled reads and writes, the client's timeout, one client on two loops in two threads, `fork()`, a cancelled write while no loop runs, and the CPU of an idle process. |
| `pauses.py` | The longest pause of a task sleeping 1 ms at a time beside a find of 10,000 and of 100,000 documents. |
| `results/` | The JSON that `bench_calls.py` wrote for the tables below (`matrix1`, `matrix2`), the output of `scripts/benchmark.py` and `scripts/benchmark_odms.py` on both wheels (`benchmarks`), and of `pauses.py`. |

## Run it

Build main's wheel and the patched one as `scripts/benchmark.py` says (`--profile dist`), the
patched one with `RUSTFLAGS="--cfg tokio_unstable"` (loop mode reads the I/O driver's count of
readiness events), into two virtual environments, and start a server pinned away from the client:

```sh
git apply spikes/wakeups/loop-driven-runtime.patch
RUSTFLAGS="--cfg tokio_unstable" uv run maturin build --locked --profile dist --out target/spike -i target/spike/venv/bin/python
taskset -c 0,1 python scripts/mongodb.py serve        # prints its URI
URI=mongodb://127.0.0.1:PORT/ OUT=/tmp/results MAIN=target/main/venv SPIKE=target/spike/venv \
    CONFIGS="main spike-loop-batch" REPEATS=5 spikes/wakeups/run_matrix.sh
python spikes/wakeups/summarize.py /tmp/results
```

## How it was measured

`--profile dist` wheels of main (3a747f3) and of main with the patch, Python 3.15.0, a standalone
MongoDB 9.0.8 from `scripts/mongodb.py serve` pinned to CPUs 0 and 1 (`taskset -c 0,1`), the
client pinned to CPUs 2 and 3, on the 4-CPU aarch64 VM of the earlier measurements. CPU is
`time.process_time()` per call (every thread of the client), the loop's share from
`/proc/self/task/*/stat`. Each configuration's figure is the median over 3 or 5 runs of the
median over 5 rounds; the configurations took turns. This VM's hypervisor takes CPU time from it
now and then (`steal` in `/proc/stat`): single runs moved by up to 15%, so every comparison here
is of runs that took turns, and a difference is claimed only where each pair of adjacent runs
agrees on its sign.

## What a command costs on main, and where

| call | CPU per call | the loop's thread | the runtime's thread | time per call |
| --- | ---: | ---: | ---: | ---: |
| `find_one` by `_id` | 82.5 µs | 34.5 µs | 48.8 µs | 145 µs |
| `insert_one` | 77.8 µs | 30.7 µs | 46.6 µs | 145 µs |
| find 100 | 244 µs | 189 µs | 57 µs | 333 µs |
| find 10,000 | 19.1 ms | 17.8 ms | 1.3 ms | 21.1 ms |
| 200 `find_one` at once, per call | 31.2 µs | 13.2 µs | 18.4 µs | 21.6 µs |

(3 runs; the first matrix below.) Confined to one CPU (`taskset -c 2`), the same wheel spends
65.5 µs on a `find_one` and 56.4 µs on an `insert_one`: about 17 to 21 µs of each command is the
cost of waking threads on another, idle CPU.

`strace -f` of 1,000 `find_one` calls shows the three wake-ups of each command:

1. The loop's thread queues the call's task and writes Tokio's eventfd (`write(9, …, 8)`): the
   runtime's one worker sleeps in `epoll_pwait` holding the I/O driver, and wakes.
2. The worker sends the command (`sendto`) and sleeps in `epoll_pwait` again; the reply wakes it
   (`recvfrom`).
3. The worker queues the outcome and writes the loop's pipe (`write(7, "\1", 1)`); the loop's
   `epoll_pwait` returns, it reads the pipe and builds the result.

Per command: on the loop's thread 2 `epoll_pwait`, 1 `getpid`, 1 `read`, 1 `write`; on the worker
2 `epoll_pwait`, 1 `sendto`, 1 `recvfrom`, 1 `write`. The worker sleeps twice per command and the
loop once (voluntary context switches from `/proc/self/task/*/status`). The driver's own tasks
(the pool's worker, the implicit session's async drop) run on the same worker and wake no other
thread. With 200 calls in flight no thread sleeps (0.12 switches per call on the loop, 0.01 on
the worker): there the cost per call is the work, 31 µs.

## Cheaper hand-offs inside the current design

| call | main | spin 20 µs | spin 50 µs | current-thread runtime | main on one CPU |
| --- | ---: | ---: | ---: | ---: | ---: |
| `find_one` | 82.5 µs | 105.8 µs | 115.5 µs | 78.8 µs | 65.5 µs |
| `insert_one` | 77.8 µs | 97.0 µs | 104.7 µs | 72.3 µs | 56.4 µs |
| find 100 | 244 µs | 266 µs | 286 µs | 235 µs | 223 µs |
| find 10,000 | 19.1 ms | 18.8 ms | 18.5 ms | 19.1 ms | 19.0 ms |
| 200 `find_one` at once | 31.2 µs | 31.0 µs | 31.8 µs | 28.3 µs | 25.1 µs |

(CPU per call, median of 3 runs that took turns: `results/matrix1`.)

- **Spinning before parking** (the worker, having finished a call, spins up to N µs for the next
  one before it sleeps) costs 19 to 42 µs more per call (`find_one` 23 and 33 µs with spins of 20
  and 50 µs, `insert_one` 19 and 27 µs, a find of 100 21 and 42 µs): the next call comes 30 µs or more
  later (the loop must wake, build the result and run the caller's Python first), so the spin
  burns more than the wake-up it sometimes saves. The time per call does not improve either.
- **Waking the loop only when it is not polling** and **batching completions** are what main does
  already: the first outcome after a drain writes the pipe, and later ones while the loop has not
  drained write nothing. In a command made alone the loop is asleep in `epoll_pwait`, so it must
  be woken.
- **A current-thread runtime on a thread of its own** instead of a multi-thread runtime with one
  worker looked 4 to 6 µs cheaper per command in the first matrix, but over 5 more runs that took
  turns with main (`results/matrix2`), the paired differences for `find_one` were +11.8, −7.0,
  −17.2, +1.9 and +3.5 µs: no repeatable saving for a single command. With 200 calls in flight it
  costs 0.2 to 4.3 µs less per call in each pair (median −6.8%). The same three wake-ups happen:
  the scheduler is not what costs.
- **The driver's background tasks** wake no other thread with one worker.

Within this design, each command made alone needs three wake-ups of a sleeping thread, and none
of these hand-offs removes one without spending more CPU than it saves.

## Running the I/O on the event loop's thread

Loop mode builds a current-thread Tokio runtime and has each event loop watch its I/O driver's
epoll descriptor (`loop.add_reader`). A call spawns its task and turns the runtime at once, on the
loop's thread, inside `Runtime::block_on`: the command is sent before the call returns its
future. When the reply arrives, the descriptor becomes readable, the loop's callback turns the
runtime again, the task finishes and the loop builds the result in the same callback: no pipe, no
other thread. A turn ends once a poll of the driver without blocking finds no I/O event that it
did not already run the tasks of (Tokio's `on_thread_park` hook and the I/O driver's count of
readiness events, `--cfg tokio_unstable`). With `BSONIC_SPIKE_BATCH=1`, calls made while others
are in flight are spawned together by one turn scheduled with `call_soon`. A `call_later` tick
every 10 ms turns the runtime for Tokio's timers.

| call | main | loop | loop, batched | main on uvloop | loop, batched, on uvloop |
| --- | ---: | ---: | ---: | ---: | ---: |
| `find_one` | 84.6 µs | 58.6 µs | 59.8 µs | 82.3 µs | 57.1 µs |
| `insert_one` | 77.6 µs | 52.2 µs | 53.0 µs | 77.6 µs | 50.5 µs |
| find 100 | 243 µs | 210 µs | 225 µs | 250 µs | 215 µs |
| find 10,000 | 18.9 ms | 18.6 ms | 19.8 ms | 20.0 ms | 19.3 ms |
| 200 `find_one` at once | 32.1 µs | 30.5 µs | 23.2 µs | 32.4 µs | 21.7 µs |

Time per call:

| call | main | loop | loop, batched | main on uvloop | loop, batched, on uvloop |
| --- | ---: | ---: | ---: | ---: | ---: |
| `find_one` | 148 µs | 107 µs | 108 µs | 145 µs | 104 µs |
| `insert_one` | 144 µs | 100 µs | 102 µs | 146 µs | 101 µs |
| find 100 | 327 µs | 275 µs | 294 µs | 334 µs | 287 µs |
| find 10,000 | 20.9 ms | 20.5 ms | 21.7 ms | 22.1 ms | 21.3 ms |
| 200 `find_one` at once | 22.2 µs | 30.5 µs | 23.2 µs | 22.7 µs | 21.7 µs |

(Median of 5 runs that took turns, `results/matrix2`; the unbatched loop column is from the 3 runs
of `results/matrix1`, whose main column read 82.5, 77.8, 244 µs, 19.1 ms and 31.2 µs.)

In each of the 5 pairs of adjacent runs, batched loop mode cost less CPU than main: `find_one`
18.3 to 32.7 µs less (median −29%), `insert_one` 17.5 to 27.8 µs (−32%), a find of 100 8 to 35 µs
(−8%), 200 calls at once 6.5 to 13.4 µs per call (−29%). A find of 10,000 cost +5% (four pairs
of five), the driver now reading 3 MB on the loop's thread. Each command made alone now sleeps
once, for the reply, as PyMongo's async client does: on the loop's thread `sendto`, `recvfrom`,
2 or 3 `epoll_pwait` (asyncio's and the turns' polls without blocking) and the pipe's `read`
(which a production version would skip). Without batching, 200 calls at once take 41% longer
than on main, each turning the runtime on its own; batched, they take 4% longer on asyncio and
4% less on uvloop. Releasing the GIL during each turn costs about 2 µs per command.

### The project's benchmarks

`scripts/benchmark.py`, 3 runs of each wheel taking turns (`run_benchmarks.sh`, median of each
row, `results/benchmarks`; loop mode batched, `taskset -c 2,3`, MongoDB 9.0.8 standalone). The
PyMongo rows run in the same processes and did not move, which bounds the noise:

| row | CPU, main | CPU, loop | change | time, main | time, loop |
| --- | ---: | ---: | ---: | ---: | ---: |
| get one by id, bsonic models | 79.5 µs | 60.8 µs | −23.5% | 139.2 µs | 108.2 µs |
| get one by id, bsonic dicts | 75.5 µs | 56.9 µs | −24.6% | 133.1 µs | 103.1 µs |
| get one by id, PyMongo dicts | 136.7 µs | 136.5 µs | −0.1% | 184.2 µs | 184.0 µs |
| find 100, bsonic models | 261.3 µs | 252.0 µs | −3.6% | 341.9 µs | 320.7 µs |
| find 100, bsonic dicts | 242.2 µs | 228.4 µs | −5.7% | 322.2 µs | 292.8 µs |
| find 10,000, bsonic models | 20.29 ms | 20.52 ms | +1.1% | 22.27 ms | 22.43 ms |
| find 100,000, bsonic models | 236.4 ms | 239.5 ms | +1.3% | 254.9 ms | 257.9 ms |
| insert one, bsonic models | 81.2 µs | 62.2 µs | −23.4% | 143.7 µs | 110.6 µs |
| insert one, bsonic dicts | 70.5 µs | 51.4 µs | −27.1% | 132.3 µs | 100.2 µs |
| insert 1,000 in one call, bsonic models | 6.58 ms | 6.54 ms | −0.6% | 8.31 ms | 8.23 ms |
| insert 1,000 in one call, PyMongo dicts | 3.80 ms | 3.77 ms | −0.8% | 5.39 ms | 5.33 ms |

The pydantic rows moved as the native ones did (get by id −22 to −23%, insert one −22%).

`scripts/benchmark_odms.py`, 2 runs of each wheel taking turns (median), the bsonic rows, and
the rows the README's tables do not have:

| row | CPU, main | CPU, loop | change |
| --- | ---: | ---: | ---: |
| get one by id, bsonic models | 80.5 µs | 61.7 µs | −23.4% |
| find 100, bsonic models | 264.1 µs | 249.6 µs | −5.5% |
| find 10,000, bsonic models | 20.40 ms | 20.54 ms | +0.7% |
| insert one, bsonic models | 82.3 µs | 62.5 µs | −24.1% |
| insert 1,000 in one call, bsonic models | 6.79 ms | 6.58 ms | −3.2% |
| change a field, save, bsonic models | 96.1 µs | 77.8 µs | −19.1% |
| delete one by id, bsonic models | 77.8 µs | 59.6 µs | −23.3% |
| count with a filter, bsonic models | 259.2 µs | 280.4 µs | +8.2% |
| count with a filter, PyMongo dicts | 334.8 µs | 377.6 µs | +12.8% |

MongoEngine's, Beanie's and PyMongo's rows moved by under 2%, but for the count: a count with a
filter takes the server 15 ms, during which loop mode's 10 ms tick turns the runtime, and every
variant in the process paid for it, PyMongo's too. That is the tick's cost in a process whose
calls wait long on the server.

### How long a large read blocks the loop

`pauses.py`, 2 runs of each (`results/pauses.txt`): the longest gap between the wake-ups of a task
that sleeps 1 ms at a time beside a find of 10,000 documents was 16.9 to 17.5 ms on main and 18.1
to 18.4 ms in loop mode, and beside a find of 100,000 about 28 ms in both. Building a batch's
documents dominates the longest step either way; loop mode adds about a millisecond, the driver
reading the batch's bytes on the loop's thread.

### What loop mode keeps, and what it breaks

`check_loop_mode.py` on the prototype, against main's runtime:

| | main | loop mode |
| --- | --- | --- |
| calls on asyncio and on uvloop | ok | ok |
| a cancelled read; a cancelled write reports `operation.cancelled` | ok | ok |
| the client's `timeout` (100 ms) on a command the server holds | fires after 103 ms | fires after 123 ms: Tokio's timers run only when the loop turns the runtime, and the prototype ticks every 10 ms |
| one client on two event loops in two threads | ok | ok (with the GIL; each I/O event wakes both loops, and one runs the other's tasks) |
| a forked child | ok | ok |
| a write cancelled as its event loop closes, 400 ms after the server answered it, with no loop running | finished: its connection is back in the pool | not finished: its connection is still in use until some loop turns the runtime again |
| CPU of an idle process with a client | 0.5 ms per second | 8.7 ms per second (the 10 ms tick) |

What a production version would have to solve, and what each costs, is in the ADR draft.

## Other findings

- Tokio keeps two descriptors of the one epoll instance (mio's registry is a `dup()`); either can
  be watched.
- Under `strace`, a command in loop mode often finishes inside the call's own turn, because
  tracing slows the call down until the reply is there; the counts per call above come from
  `/proc`, not from the trace, for that reason.
