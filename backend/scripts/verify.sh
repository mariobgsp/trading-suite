#!/usr/bin/env bash
# verify.sh - backend suite, minus the invariant tests whose inputs have not changed.
#
# test_plan_conformance / momentum / regimes re-derive the whole plan gate chain
# from the study's own bars: 518s of the suite's 544s (measured 2026-12-13, this
# machine). They can only change when app/plan or those test files change, so they
# run only when those paths are dirty against HEAD.
#
#   scripts/verify.sh          fast: 31 files, ~26s
#   scripts/verify.sh --all    full: 34 files, ~544s
#   scripts/verify.sh --dry-run  print the decision, run nothing
set -euo pipefail
cd "$(dirname "$0")/.."

SLOW="tests/test_plan_conformance.py tests/test_plan_momentum.py tests/test_plan_regimes.py"
WATCH="app/plan tests/test_plan_conformance.py tests/test_plan_momentum.py tests/test_plan_regimes.py"

mode=fast
if [ "$#" -gt 0 ] && [ "$1" = "--all" ]; then mode=full; fi
if [ -n "$(git status --porcelain -- $WATCH)" ]; then mode=full; fi

if [ "$#" -gt 0 ] && [ "$1" = "--dry-run" ]; then
  echo "verify: mode=$mode (slow files: $SLOW)"
  exit 0
fi

if [ "$mode" = "full" ]; then
  echo "verify: full suite (plan paths dirty or --all)"
  exec .venv/bin/python -m pytest tests -q -p no:warnings
fi

keep=$(ls tests/test_*.py | grep -v -e test_plan_conformance -e test_plan_momentum -e test_plan_regimes)
echo "verify: fast suite, slow invariant tests skipped (use --all) - $(echo "$keep" | wc -l) files"
exec .venv/bin/python -m pytest $keep -q -p no:warnings
