"""Prints the write-up's tables (Markdown) from results/*.json.

python bench/report.py
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

RESULTS = Path(__file__).resolve().parent.parent / "results"


def load(stem: str) -> dict[str, Any] | None:
    path = RESULTS / f"{stem}.json"
    return json.loads(path.read_text()) if path.exists() else None


def t(seconds: float) -> str:
    if seconds < 1e-3:
        return f"{seconds * 1e6:.0f} µs" if seconds >= 1e-5 else f"{seconds * 1e6:.1f} µs"
    if seconds < 1:
        return f"{seconds * 1e3:.1f} ms" if seconds < 0.1 else f"{seconds * 1e3:.0f} ms"
    return f"{seconds:.2f} s"


def ns(seconds: float, n: int) -> str:
    return f"{seconds / n * 1e9:,.0f}"


def table(header: list[str], rows: list[list[str]]) -> str:
    align = ["---"] + ["---:"] * (len(header) - 1)
    lines = ["| " + " | ".join(header) + " |", "| " + " | ".join(align) + " |"]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return "\n".join(lines)


def fetch() -> None:
    data = load("fetch-3.15")
    if not data:
        return
    rows = []
    for label, sizes in data["fetch"].items():
        rows.append([label] + [f"{t(r['wall'])} ({t(r['gil'])})" for r in sizes.values()])
    print("### Fetch, wall time (CPU time on threads holding the GIL)\n")
    print(table(["", "1", "100", "10,000", "100,000"], rows))
    print()


def decode() -> None:
    gil = load("decode-3.15")
    if not gil:
        return
    free = load("decode-3.15t")
    abi3 = load("decode-abi3-3.15")
    rows = []
    for label, sizes in gil["decode"]["rows"].items():
        row = [label] + [ns(seconds, int(n)) for n, seconds in sizes.items()]
        row.append(
            ns(free["decode"]["rows"][label]["10000"], 10_000) if free and label in free["decode"]["rows"] else ""
        )
        row.append(
            ns(abi3["decode"]["rows"][label]["10000"], 10_000) if abi3 and label in abi3["decode"]["rows"] else ""
        )
        rows.append(row)
    print("### Decoding, ns per document (3.15; then 3.15t and the stable ABI at 10,000)\n")
    print(table(["", "1", "100", "10,000", "100,000", "3.15t, 10,000", "abi3, 10,000"], rows))
    print()
    guarded = load("decode-guarded-3.15")
    if guarded:
        rows = [
            [label] + [ns(seconds, int(n)) for n, seconds in sizes.items()]
            for label, sizes in guarded["decode"]["rows"].items()
        ]
        print("### Slots dataclasses with and without their own __setattr__, ns per document (one run)\n")
        print(table(["", "1", "100", "10,000", "100,000"], rows))
        print()
    reads = load("reads-3.15")
    if reads:
        free = load("reads-3.15t")
        rows = []
        for label, seconds in reads["reads"].items():
            row = [label, f"{seconds / 10_000 / 15 * 1e9:.1f}"]
            row.append(f"{free['reads'][label] / 10_000 / 15 * 1e9:.1f}" if free and label in free["reads"] else "")
            rows.append(row)
        print("### Reading a field of a decoded instance, ns per read\n")
        print(table(["", "3.15", "3.15t"], rows))
        print()


def encode() -> None:
    gil = load("encode-3.15")
    if not gil:
        return
    free = load("encode-3.15t")
    rows = []
    for label, sizes in gil["encode"]["rows"].items():
        row = [label, t(sizes["1"]), ns(sizes["10000"], 10_000)]
        row.append(
            ns(free["encode"]["rows"][label]["10000"], 10_000) if free and label in free["encode"]["rows"] else ""
        )
        rows.append(row)
    print("### Encoding: one document, and ns per document of 10,000\n")
    print(table(["", "1 document", "10,000 (ns/doc)", "3.15t, 10,000"], rows))
    print()


def bridge() -> None:
    data = load("bridge-3.15")
    if not data:
        return
    rows = [[label, t(r["wall"]), t(r["cpu"]), t(r["gil"])] for label, r in data["bridge"].items()]
    print("### Awaits, per await\n")
    print(table(["", "wall", "CPU (all threads)", "CPU holding the GIL"], rows))
    print()


def gil() -> None:
    for stem in ("gil-3.15", "gil-3.15t"):
        data = load(stem)
        if not data:
            continue
        print(f"### {stem}\n")
        rows = [[label, ns(s, 10_000)] for label, s in data["where"].items()]
        print(table(["10,000 documents into dataclasses", "ns/doc"], rows))
        print()
        alone = data["spins_per_ms_alone"]
        rows = [[label, t(r["wall"]), f"{r['spins_per_ms'] / alone:.0%}"] for label, r in data["contended"].items()]
        print(table(["decoding on another thread, loop thread busy", "decode wall", "loop thread's progress"], rows))
        print()
        rows = [[f"{threads} thread(s)", t(s), ns(s, 100_000)] for threads, s in data["parallel"].items()]
        print(table(["100,000 documents split over", "wall", "ns/doc"], rows))
        print()


def stall() -> None:
    data = load("fetch-3.15")
    stalls = data and data.get("stall")
    if not stalls:
        data = load("stall-3.15")
        stalls = data and data.get("stall")
    if not stalls:
        return
    rows = [
        [label, t(r["wall"]), t(r["median_gap"]), t(r["max_gap"]), f"{r['gc_count']:.0f}", t(r["gc_seconds"])]
        for label, r in stalls.items()
    ]
    print("### 100,000 documents while a 1 ms ticker runs\n")
    print(table(["", "wall", "median gap", "longest gap", "GC collections", "GC time"], rows))
    print()


if __name__ == "__main__":
    fetch()
    decode()
    encode()
    bridge()
    gil()
    stall()
