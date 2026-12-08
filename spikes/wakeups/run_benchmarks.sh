#!/usr/bin/env bash
# scripts/benchmark.py and scripts/benchmark_odms.py on main's wheel and on the prototype in loop
# mode, taking turns: URI=... OUT=... MAIN=venv SPIKE=venv ./run_benchmarks.sh
set -uo pipefail
repo=$(cd "$(dirname "$0")/../.." && pwd)
mkdir -p "$OUT"
run() {  # name venv script repeat [env...]
  local name=$1 venv=$2 script=$3 repeat=$4; shift 4
  env "$@" taskset -c 2,3 "$venv/bin/python" "$repo/scripts/$script" --uri "$URI" > "$OUT/$script-$name-$repeat.txt" 2>&1 \
    || echo "FAILED $script $name $repeat"
  echo "done $script $name $repeat"
}
for repeat in 1 2 3; do
  run main "$MAIN" benchmark.py $repeat
  run loop "$SPIKE" benchmark.py $repeat BSONIC_SPIKE_MODE=loop BSONIC_SPIKE_BATCH=1
done
for repeat in 1 2; do
  run main "$MAIN" benchmark_odms.py $repeat
  run loop "$SPIKE" benchmark_odms.py $repeat BSONIC_SPIKE_MODE=loop BSONIC_SPIKE_BATCH=1
done
