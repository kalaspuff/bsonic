"""Medians of scripts/benchmark.py's or benchmark_odms.py's measurements per wheel, and the change.

    python compare_benchmarks.py DIR benchmark.py main loop

Reads ``DIR/<script>-<name>-<repeat>.txt`` (run_benchmarks.sh's output): the lines each script
prints as it measures (``<row> <variant> <cpu> CPU <time> per call``).
"""

import collections
import pathlib
import re
import statistics
import sys

directory, script, before, after = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
LINE = re.compile(r"^(?P<head>.+?) +(?P<cpu>[\d.,]+ (?:µs|ms|s)) CPU +(?P<wall>[\d.,]+ (?:µs|ms|s)) per call")
# The rows are padded to 24 characters and the variants to 22, but some are longer.
ROWS = re.compile(r"^(?P<row>get one by id|find one by an indexed field|find [\d,]+|insert one|insert [\d,]+ in one call|"
                  r"change a field, save|count with a filter|delete one by id[^ ]*(?: \([^)]*\))?) +(?P<variant>.+)$")
UNITS = {"µs": 1e-6, "ms": 1e-3, "s": 1.0}


def seconds(text: str) -> float:
    number, unit = text.split()
    return float(number.replace(",", "")) * UNITS[unit]


def load(name: str) -> dict[tuple[str, str], list[tuple[float, float]]]:
    found: dict[tuple[str, str], list[tuple[float, float]]] = collections.defaultdict(list)
    for path in sorted(directory.glob(f"{script}-{name}-*.txt")):
        for line in path.read_text().splitlines():
            if (match := LINE.match(line)) and (named := ROWS.match(match["head"])):
                key = (named["row"].strip(), named["variant"].strip())
                found[key].append((seconds(match["cpu"]), seconds(match["wall"])))
    return found


def fmt(value: float) -> str:
    return f"{value * 1e6:.1f} µs" if value < 1e-3 else f"{value * 1e3:.2f} ms" if value < 1 else f"{value:.3f} s"


a, b = load(before), load(after)
print(f"| row | variant | CPU {before} | CPU {after} | change | time {before} | time {after} | runs |")
print("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |")
for key in a:
    if key not in b:
        continue
    cpu_a = statistics.median(v[0] for v in a[key])
    cpu_b = statistics.median(v[0] for v in b[key])
    wall_a = statistics.median(v[1] for v in a[key])
    wall_b = statistics.median(v[1] for v in b[key])
    print(
        f"| {key[0]} | {key[1]} | {fmt(cpu_a)} | {fmt(cpu_b)} | {(cpu_b - cpu_a) / cpu_a:+.1%} | {fmt(wall_a)} | "
        f"{fmt(wall_b)} | {len(a[key])}/{len(b[key])} |"
    )
