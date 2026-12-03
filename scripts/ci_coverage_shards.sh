#!/bin/bash
# CI only: the `coverage` job's check that every `tests` shard reported
# (spec 043 FR-004). Usage: ci_coverage_shards.sh DIR COUNT. Exits 0 only when
# DIR holds exactly `.coverage.shard-0` … `.coverage.shard-(COUNT-1)`; otherwise
# names the missing shards, so the gate never runs on a partial total. An
# absent DIR (no shard uploaded anything) is zero files, not a `find` error.
set -euo pipefail

dir=$1
count=$2
missing=""
for i in $(seq 0 $((count - 1))); do
  [ -f "$dir/.coverage.shard-$i" ] || missing="$missing $i"
done
found=0
if [ -d "$dir" ]; then
  found=$(find "$dir" -maxdepth 1 -name '.coverage.shard-*' | wc -l | tr -d '[:space:]')
fi
if [ -n "$missing" ] || [ "$found" -ne "$count" ]; then
  echo "::error::coverage data from $found of $count shards; missing shard(s):${missing:- none}"
  exit 1
fi
echo "coverage data from all $count shards"
