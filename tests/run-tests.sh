#!/usr/bin/env bash
# tests/run-tests.sh — the single entrypoint for the EpiAwareAgents test suite
# (DESIGN §8, harness/INTERFACE.md §5, PAIN-POINTS R-a). Runs the WHOLE
# pipeline's selectors, guards, and adapters against harness/adapters/mock with
# zero model calls and zero real network (only loopback, via tests/lib/fakegh.py).
#
# Picks a runner by DETECTING what's on PATH, per the build brief:
#   * `bats` present AND tests/*.bats files exist  -> run those with bats.
#   * otherwise                                     -> tests/runner.py, a
#     stdlib-only Python (unittest) runner covering the exact same ground.
# This repo's dev/CI environment does not ship bats, so today that always
# means the Python runner; the bats path is left wired up so a host that DOES
# have bats can drop in equivalent *.bats files later without touching this
# script (see "Adding bats coverage later" below).
#
# Usage:
#   tests/run-tests.sh                  # run everything
#   tests/run-tests.sh cases.test_gh_write            # one module (python runner)
#   tests/run-tests.sh cases.test_gh_write.TestGhWriteDenyAndCaps.test_denies_pr_merge
#
# Exit: 0 all passed; 1 one or more failures; 2 usage/setup error.
set -euo pipefail

HERE="$(cd -- "$(dirname -- "$(readlink -f -- "$0")")" && pwd)"
REPO_ROOT="$(dirname -- "$HERE")"

command -v python3 >/dev/null 2>&1 || { echo "run-tests.sh: python3 not found on PATH" >&2; exit 2; }

BATS_FILES=("$HERE"/*.bats)
if command -v bats >/dev/null 2>&1 && [ -e "${BATS_FILES[0]}" ]; then
  echo "run-tests.sh: using bats ($(command -v bats))" >&2
  exec bats "${BATS_FILES[@]}"
fi

echo "run-tests.sh: bats not found (or no tests/*.bats present) — using tests/runner.py" >&2
exec python3 "$HERE/runner.py" "$@"
