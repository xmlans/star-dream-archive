#!/usr/bin/env bash
# Run backend/test_sd in parallel shards. Every test creates its own database and
# buckets, so shards do not interact.
# Usage: scripts/sd-dev/test-backend.sh [shards]
set -uo pipefail
cd "$(dirname "$0")/../../backend"
shards="${1:-6}"
logs="$(mktemp -d)"
trap 'rm -rf "$logs"' EXIT

# deal files round-robin, largest first
mapfile -t files < <(ls -S test_sd/test_*.py)
pids=()
for ((i = 0; i < shards; i++)); do
  group=()
  for ((j = i; j < ${#files[@]}; j += shards)); do group+=("${files[j]}"); done
  [[ ${#group[@]} -eq 0 ]] && continue
  uv run --no-sync --group test pytest -q -p no:cacheprovider "${group[@]}" >"$logs/$i" 2>&1 &
  pids+=("$!")
done
status=0
for pid in "${pids[@]}"; do wait "$pid" || status=1; done
grep -hE "^(FAILED|ERROR) |^E  |(passed|failed|error).* in " "$logs"/* || cat "$logs"/*
exit "$status"
