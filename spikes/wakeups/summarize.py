"""Medians over the repeats of run_matrix.sh's results: ``python summarize.py DIR [config ...]``."""

import collections
import json
import pathlib
import statistics
import sys

directory = pathlib.Path(sys.argv[1])
wanted = sys.argv[2:]
runs: dict[str, list[dict]] = collections.defaultdict(list)
for path in sorted(directory.glob("*.json")):
    data = json.loads(path.read_text())
    runs[data["label"]].append(data["results"])
labels = wanted or sorted(runs)
calls = list(next(iter(runs.values()))[0])


def fmt(seconds: float) -> str:
    return f"{seconds * 1e6:.1f} µs" if seconds < 1e-3 else f"{seconds * 1e3:.2f} ms"


for key, title in (("cpu", "CPU per call"), ("wall", "time per call"), ("loop_cpu", "loop's thread"), ("other_cpu", "other threads")):
    print(f"\n{title} (median of {min(len(runs[label]) for label in labels if label in runs)} runs; [min - max])")
    print("| call | " + " | ".join(labels) + " |")
    print("| --- |" + " ---: |" * len(labels))
    for call in calls:
        cells = []
        for label in labels:
            values = [run[call][key] for run in runs.get(label, []) if call in run]
            cells.append(f"{fmt(statistics.median(values))} [{fmt(min(values))}-{fmt(max(values))}]" if values else "")
        print(f"| {call} | " + " | ".join(cells) + " |")
