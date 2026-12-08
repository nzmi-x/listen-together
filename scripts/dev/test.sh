#!/usr/bin/env bash
# Two services, one contract: run both suites, stop at the first failure.
set -euo pipefail
cd "$(dirname "$0")/../.."
for d in origin session; do
  [ -d "$d" ] || continue
  echo "==> $d"
  ( cd "$d" && uv run pytest -q )
done
