#!/usr/bin/env bash
# Builds the prototype into the active virtualenv and runs every benchmark against a local
# mongod (seeded with bench/seed.py). Results land in results/*-<python>.json.
#
#   source .venv/bin/activate && bench/run_all.sh [--abi3] [--no-fetch]
set -euo pipefail
cd "$(dirname "$0")/.."
features=()
fetch=1
for arg in "$@"; do
  case "$arg" in
    --abi3) features=(--features abi3) ;;
    --no-fetch) fetch=0 ;;
  esac
done
# Python prefers a version-specific extension over an abi3 one: remove earlier builds.
rm -f python/spike_decode/_native*.so
maturin develop --release -q "${features[@]}"
cd bench
python check.py
if [[ ${#features[@]} -gt 0 ]]; then
  # The stable-ABI build: decoding and encoding only, to compare with the version-specific one.
  python bench_decode.py --only "Rust"
  exit 0
fi
python bench_decode.py
python bench_encode.py
python bench_reads.py
python bench_gil.py
if [[ $fetch == 1 ]]; then
  python bench_bridge.py
  python bench_fetch.py
fi
