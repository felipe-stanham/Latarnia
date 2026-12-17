#!/usr/bin/env bash
# T-0031 acceptance runner (docs/Tasks/T-0031.md ## Acceptance Criteria), local ENV=dev.
#   001-024 -> tests/cache/t31_check.py <n>  (entries in the order the task lists them)
#   025     -> test_suite_green: t31_check.py 025diff (existing tests unchanged vs BASE), then the
#              full pytest suite. It uses fixed DB names: run it when no other pytest is running.
#   x01 x02 -> extra checks, no entry in the task (so no .hash): setup-token redaction, limit and audit
#              through a real uvicorn process running latarnia.main; username with a NUL byte.
# Usage: tests/cache/t31_run.sh [001 ... 025 x01 x02]
#   PY   interpreter (default: .venv/bin/python of the primary checkout).
#   SRC  code under test for everything but 025 (default: src). Point it at a pre-T-0031 src/ (with
#        templates/ next to it) as a negative control: every one must FAIL there.
#   BASE git ref holding the pre-change tests for 025 (default: dev).
cd "$(dirname "$0")/../.." || exit 2
[ "${ENV:-dev}" = "dev" ] || { echo "ENV=$ENV refused (dev only)" >&2; exit 2; }
PRIMARY=$(cd "$(git rev-parse --git-common-dir)/.." && pwd)
PY=${PY:-$PRIMARY/.venv/bin/python}
SRC=$(cd "${SRC:-src}" && pwd) || exit 2
BASE=${BASE:-dev}
export ENV=dev PYTHONDONTWRITEBYTECODE=1
fails=0
for n in ${@:-001 002 003 004 005 006 007 008 009 010 011 012 013 014 015 016 017 018 019 020 021 022 023 024 025 x01 x02}; do
  if [ "$n" = 025 ]; then
    bad=0
    "$PY" tests/cache/t31_check.py 025diff "$BASE" || bad=1
    out=$(PYTHONPATH=src "$PY" -m pytest tests/ -q -p no:cacheprovider -rsfE 2>&1) || bad=1
    printf '%s\n' "$out" | grep -E '^(SKIPPED|FAILED|ERROR|E  )|[0-9]+ (passed|failed)' | sed 's/^/  /'
    [ $bad = 0 ] && echo "PASS t31-025 test_suite_green" || { echo "FAIL t31-025 test_suite_green"; fails=$((fails+1)); }
  else
    PYTHONPATH="$SRC" "$PY" tests/cache/t31_check.py "$n" || fails=$((fails+1))
  fi
done
[ "$fails" = 0 ] && echo "ALL PASS" || { echo "FAILED: $fails"; exit 1; }
