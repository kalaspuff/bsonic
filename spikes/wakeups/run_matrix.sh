#!/usr/bin/env bash
# Runs bench_calls.py for each configuration, the configurations taking turns, REPEATS times.
#   URI=mongodb://127.0.0.1:PORT/ OUT=/tmp/bench/results MAIN=/path/venv-main SPIKE=/path/venv-spike ./run_matrix.sh
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
REPEATS=${REPEATS:-3}
ROUNDS=${ROUNDS:-5}
mkdir -p "$OUT"
configs=(${CONFIGS:-main spike-threaded spike-spin20 spike-spin50 spike-current spike-loop spike-loop-detach main-1cpu})
for repeat in $(seq 1 "$REPEATS"); do
  for config in "${configs[@]}"; do
    cpus=2,3; venv=$SPIKE; mode=""; extra=()
    case $config in
      main) venv=$MAIN ;;
      main-1cpu) venv=$MAIN; cpus=2 ;;
      main-uvloop) venv=$SPIKE; mode=threaded; extra=(--uvloop) ;;
      spike-threaded) mode=threaded ;;
      spike-spin20) mode=spin:20 ;;
      spike-spin50) mode=spin:50 ;;
      spike-current) mode=current ;;
      spike-loop) mode=loop ;;
      spike-loop-uvloop) mode=loop; extra=(--uvloop) ;;
      spike-loop-detach) mode=loop; export BSONIC_SPIKE_DETACH=1 ;;
      spike-loop-batch) mode=loop; export BSONIC_SPIKE_BATCH=1 ;;
      spike-loop-batch-uvloop) mode=loop; export BSONIC_SPIKE_BATCH=1; extra=(--uvloop) ;;
    esac
    env BSONIC_SPIKE_MODE="$mode" taskset -c "$cpus" "$venv/bin/python" "$here/bench_calls.py" --uri "$URI" \
      --rounds "$ROUNDS" --seconds 0.5 --label "$config" --json "$OUT/$config-$repeat.json" ${extra[@]+"${extra[@]}"} \
      > "$OUT/$config-$repeat.txt" 2>&1 || echo "FAILED $config $repeat"
    unset BSONIC_SPIKE_DETACH BSONIC_SPIKE_BATCH
    echo "done $config $repeat"
  done
done
