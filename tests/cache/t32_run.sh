#!/usr/bin/env bash
# T-0032 acceptance runner (docs/Tasks/T-0032.md ## Acceptance Criteria), local ENV=dev.
#   001-008 -> tests/cache/t32_check.py <n>  (real HTTP / Chromium against latarnia.main:app on a
#              free port, lifespan off, every manager faked). Exit 3 of a check = NOT RUN.
#   009     -> t32_check.py 009diff (existing tests unchanged vs BASE), the full pytest suite,
#              the real-Caddy module (any skip in it is a failure) and t21_run.sh.
# Usage: bash tests/cache/t32_run.sh [001 ...]
#   PY   interpreter (default: .venv/bin/python of the primary checkout).
#   SRC  code under test for 001-008 (default: src; its templates/ must be next to it). Point it
#        at a pre-T-0032 copy as a negative control: at least 002, 003 and 006 must FAIL there.
#   BASE git ref holding the pre-change tests for 009 (default: merge-base with dev).
cd "$(dirname "$0")/../.." || exit 2
[ "${ENV:-dev}" = "dev" ] || { echo "ENV=$ENV refused (dev only)" >&2; exit 2; }
PRIMARY=$(cd "$(git rev-parse --git-common-dir)/.." && pwd)
PY=${PY:-$PRIMARY/.venv/bin/python}
SRC=${SRC:-src}
BASE=${BASE:-$(git merge-base dev HEAD)}
export ENV=dev PYTHONDONTWRITEBYTECODE=1
fails=0
for n in ${@:-001 002 003 004 005 006 007 008 009}; do
  if [ "$n" = 009 ]; then
    bad=0
    PYTHONPATH=src "$PY" tests/cache/t32_check.py 009diff "$BASE" || bad=1
    out=$(PYTHONPATH=src "$PY" -m pytest tests/ -q -p no:cacheprovider -rsfE 2>&1) || bad=1
    printf '%s\n' "$out" | grep -E '^(SKIPPED|FAILED|ERROR)|[0-9]+ (passed|failed)' | sed 's/^/  /'
    caddy=$(PYTHONPATH=src "$PY" -m pytest tests/integration/test_caddy_forward_auth.py -q -p no:cacheprovider -rs 2>&1) || bad=1
    printf '%s\n' "$caddy" | grep -E '^SKIPPED|[0-9]+ (passed|failed|skipped)' | sed 's/^/  caddy: /'
    printf '%s\n' "$caddy" | grep -q 'skipped' && bad=1
    t21=$(PY="$PY" bash tests/cache/t21_run.sh 2>&1) || bad=1
    printf '%s\n' "$t21" | grep -E 'PASS|FAIL' | sed 's/^/  t21: /'
    [ $bad = 0 ] && echo "PASS t32-009" || { echo "FAIL t32-009"; fails=$((fails+1)); }
  else
    PYTHONPATH="$SRC" "$PY" tests/cache/t32_check.py "$n" || fails=$((fails+1))
  fi
done
[ "$fails" = 0 ] && echo "ALL PASS" || { echo "FAILED: $fails"; exit 1; }
