"""Where decoding runs, and how it takes the GIL:

* on the calling thread, or on another thread attached to Python once for the whole batch or
  once per document, while the calling thread waits without the GIL;
* on another thread while the calling thread keeps running Python code (an event loop busy with
  other tasks): how long decoding takes, and how much Python the busy thread got done;
* split over several threads (parallel only on free-threaded Python).

    python bench/bench_gil.py
"""

from __future__ import annotations

import gc
import sys
import time
from typing import Any

import data
import harness
import models
import spike_decode as sd


def contended(raw: bytes, plan: Any, per_doc: bool, keep_state: bool = False) -> dict[str, float]:
    """Decoding on another thread while this one spins in Python."""
    spins = 0
    start = time.perf_counter()
    job = sd.start_decode_thread(raw, per_doc=per_doc, keep_state=keep_state, plan=plan)
    while not job.done():
        for _ in range(200):
            spins += 1
    elapsed = time.perf_counter() - start
    result = job.result()
    count = len(result)
    del result
    return {"wall": elapsed, "spins_per_ms": spins / (elapsed * 1000), "docs": count}


def spin_rate() -> float:
    """Spins per millisecond with nothing else running."""
    spins = 0
    start = time.perf_counter()
    while time.perf_counter() - start < 0.2:
        for _ in range(200):
            spins += 1
    return spins / ((time.perf_counter() - start) * 1000)


def main() -> None:
    print(f"Python {sys.version.split()[0]} ({harness.python_label()})")
    sd.configure()
    plan = sd.plan_for(models.User)
    raw = data.encoded(10_000)
    raw_100k = data.encoded(100_000)
    small = data.encoded(200)
    results: dict[str, Any] = {}

    where = {
        "this thread, attached (one call)": lambda: sd.decode_models(raw, plan),
        "another thread, attached once": lambda: sd.decode_on_thread(raw, plan=plan),
        "another thread, attached per document": lambda: sd.decode_on_thread(raw, per_doc=True, plan=plan),
        "another thread, detached between documents": lambda: sd.decode_on_thread(
            raw, per_doc=True, keep_state=True, plan=plan
        ),
    }
    results["where"] = {}
    # Without the cyclic GC: a collection that decoding makes due runs on whichever thread next
    # runs Python bytecode (here, the calling thread), which would blur where decoding runs.
    gc.collect()
    gc.disable()
    for label, call in where.items():
        seconds = harness.measure(call)
        results["where"][label] = seconds
        print(f"10,000 docs, {label:<45} {harness.fmt(seconds):>10}  {seconds / 10_000 * 1e9:6.0f} ns/doc", flush=True)
    gc.enable()

    alone = spin_rate()
    results["spins_per_ms_alone"] = alone
    results["contended"] = {}
    for label, buffer, per_doc, keep_state in (
        ("10,000 docs, attached once", raw, False, False),
        ("200 docs, attached per document", small, True, False),
        ("200 docs, detached between documents", small, True, True),
    ):
        contended(buffer, plan, per_doc, keep_state)
        runs = [contended(buffer, plan, per_doc, keep_state) for _ in range(3)]
        best = min(runs, key=lambda r: r["wall"])
        results["contended"][label] = best
        print(
            f"busy loop thread, {label:<35} decode wall {harness.fmt(best['wall']):>10}"
            f"  loop progress {best['spins_per_ms'] / alone:6.1%} of its speed alone",
            flush=True,
        )

    results["parallel"] = {}
    for threads in (1, 2, 4):
        seconds = harness.measure(lambda: sd.decode_dicts_parallel(raw_100k, threads, plan=plan), min_samples=5)
        results["parallel"][str(threads)] = seconds
        print(
            f"100,000 docs on {threads} thread(s): {harness.fmt(seconds):>10}  {seconds / 100_000 * 1e9:6.0f} ns/doc",
            flush=True,
        )
    harness.save("gil", results)


if __name__ == "__main__":
    main()
