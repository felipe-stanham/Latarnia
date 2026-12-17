#!/usr/bin/env bash
# T-0035 acceptance runner (docs/Tasks/T-0035.md ## Acceptance Criteria), local ENV=dev.
#   001-006 -> tests/cache/t35_check.py <n>
#   007     -> t35_check.py 007diff (existing tests' assertions unchanged vs BASE), then the full
#              pytest suite. It uses fixed DB names: run it when no other pytest is running.
#   x05     -> extra check, no entry in the task (so no .hash): t35-005 under uvicorn at INFO.
# Usage: tests/cache/t35_run.sh [001 ... 007 x05]
#   PY   interpreter (default: .venv/bin/python of the primary checkout).
#   SRC  code under test for everything but 007 (default: src). Point it at a copy of src/ with the
#        pre-T-0035 routes.py (templates/ next to it) as a negative control: 001-004 and 006 must FAIL.
#        Or set T35_CONTROL=notset (audit logger reset to NOTSET after import) for the same purpose.
#   BASE git ref holding the pre-change tests for 007 (default: dev).
#   T35_SCRATCH  where temp dirs go (default: the system temp dir); removed after each check.
cd "$(dirname "$0")/../.." || exit 2
[ "${ENV:-dev}" = "dev" ] || { echo "ENV=$ENV refused (dev only)" >&2; exit 2; }
PRIMARY=$(cd "$(git rev-parse --git-common-dir)/.." && pwd)
PY=${PY:-$PRIMARY/.venv/bin/python}
SRC=$(cd "${SRC:-src}" && pwd) || exit 2
BASE=${BASE:-dev}
export ENV=dev PYTHONDONTWRITEBYTECODE=1
fails=0
for n in ${@:-001 002 003 004 005 006 007 x05}; do
  echo "== t35-$n"
  if [ "$n" = 007 ]; then
    bad=0
    "$PY" tests/cache/t35_check.py 007diff "$BASE" || bad=1
    out=$(PYTHONPATH=src "$PY" -m pytest tests/ -q -p no:cacheprovider -rsfE 2>&1) || bad=1
    printf '%s\n' "$out" | grep -E '^(SKIPPED|FAILED|ERROR|E  )|[0-9]+ (passed|failed)' | sed 's/^/  /'
    [ $bad = 0 ] && echo "PASS t35-007 test_suite_green" || { echo "FAIL t35-007 test_suite_green"; fails=$((fails+1)); }
  else
    PYTHONPATH="$SRC" "$PY" tests/cache/t35_check.py "$n" || fails=$((fails+1))
  fi
done
[ "$fails" = 0 ] && echo "ALL PASS" || { echo "FAILED: $fails"; exit 1; }
