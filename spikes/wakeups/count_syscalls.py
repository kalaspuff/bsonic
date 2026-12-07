"""System calls per call by thread, from ``strace -f -o FILE`` of trace_calls.py: ``python count_syscalls.py FILE N``."""

import collections
import re
import sys

lines = open(sys.argv[1]).read().splitlines()
calls = int(sys.argv[2])
marks = [i for i, line in enumerate(lines) if "getppid()" in line]
segment = lines[marks[0] + 1 : marks[1]]
# strace -f leaves the thread id out while a process has one thread.
main = lines[0].split()[0] if lines[0].split()[0].isdigit() else ""
names: dict[str, str] = {}
counts: collections.Counter[tuple[str, str]] = collections.Counter()
for line in segment:
    if not line.split()[0].isdigit():
        line = f"{main} {line}"
    parts = line.split(None, 1)
    if len(parts) < 2:
        continue
    tid, rest = parts
    if re.match(r"\d\d:\d\d:\d\d", rest):  # strace -tt
        rest = rest.split(None, 1)[1]
    match = re.match(r"(<\.\.\. )?(\w+)", rest)
    if not match or match.group(1):
        continue
    who = "loop" if tid == main else f"thread {tid}"
    counts[(who, match.group(2))] += 1
for (who, name), count in sorted(counts.items()):
    print(f"{who:<14} {name:<18} {count / calls:8.2f} per call")
