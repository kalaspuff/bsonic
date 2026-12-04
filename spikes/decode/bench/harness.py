"""Timing helpers: medians of repeated runs, results kept as JSON next to the spike."""

from __future__ import annotations

import gc
import json
import os
import platform
import statistics
import sys
import sysconfig
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

RESULTS = Path(__file__).resolve().parent.parent / "results"
SIZES = (1, 100, 10_000, 100_000)


def python_label() -> str:
    gil = "t" if sysconfig.get_config_var("Py_GIL_DISABLED") else ""
    return f"{sys.version_info.major}.{sys.version_info.minor}{gil}"


def measure(fn: Callable[[], Any], *, min_time: float = 0.4, min_samples: int = 7, max_samples: int = 200) -> float:
    """Median seconds per call. Small calls run in loops of at least ~2 ms per sample; results are
    freed outside the timed region (deallocation is not counted)."""
    fn()
    start = time.perf_counter()
    result = fn()
    once = time.perf_counter() - start
    del result
    inner = max(1, int(0.002 / max(once, 1e-9)))
    samples: list[float] = []
    total = 0.0
    while (len(samples) < min_samples or total < min_time) and len(samples) < max_samples:
        kept = []
        start = time.perf_counter()
        for _ in range(inner):
            kept.append(fn())
        elapsed = time.perf_counter() - start
        del kept
        samples.append(elapsed / inner)
        total += elapsed
    return statistics.median(samples)


def run_table(
    name: str,
    variants: dict[str, Callable[[int], Callable[[], Any]]],
    sizes: tuple[int, ...] = SIZES,
    *,
    gc_enabled: bool = True,
) -> dict[str, Any]:
    """Times every variant at every size; `variants` map a label to a factory that prepares the
    input for `n` documents and returns the call to time."""
    rows: dict[str, dict[str, float]] = {}
    for label, factory in variants.items():
        rows[label] = {}
        for n in sizes:
            call = factory(n)
            gc.collect()
            if not gc_enabled:
                gc.disable()
            try:
                seconds = measure(call, min_samples=5 if n >= 100_000 else 7)
            finally:
                gc.enable()
            rows[label][str(n)] = seconds
            print(f"{name:>10} {label:<58} n={n:<7} {fmt(seconds):>10}  {seconds / n * 1e9:>8.0f} ns/doc", flush=True)
            del call
            gc.collect()
    return {"table": name, "python": python_label(), "gc": gc_enabled, "rows": rows}


def python_threads_cpu_ns() -> dict[int, int]:
    """CPU time of every Python thread (they hold the GIL while they run Python code)."""
    import threading

    clocks = {}
    for thread in threading.enumerate():
        if thread.ident is None:
            continue
        try:
            clocks[thread.ident] = time.clock_gettime_ns(time.pthread_getcpuclockid(thread.ident))
        except (OSError, ProcessLookupError):
            pass
    return clocks


def python_cpu_since(before: dict[int, int]) -> int:
    after = python_threads_cpu_ns()
    return sum(after[ident] - before.get(ident, 0) for ident in after)


def fmt(seconds: float) -> str:
    if seconds < 1e-3:
        return f"{seconds * 1e6:.1f} µs"
    if seconds < 1:
        return f"{seconds * 1e3:.2f} ms"
    return f"{seconds:.2f} s"


def machine() -> dict[str, Any]:
    return {
        "python": sys.version.split()[0] + (" (free-threaded)" if sysconfig.get_config_var("Py_GIL_DISABLED") else ""),
        "platform": platform.platform(),
        "machine": platform.machine(),
        "cpus": os.environ.get("FCTL_SANDBOX_CPUS") or os.cpu_count(),
    }


def save(stem: str, payload: dict[str, Any]) -> Path:
    RESULTS.mkdir(exist_ok=True)
    path = RESULTS / f"{stem}-{python_label()}.json"
    path.write_text(json.dumps({"machine": machine(), **payload}, indent=1, ensure_ascii=False) + "\n")
    print(f"wrote {path}")
    return path
