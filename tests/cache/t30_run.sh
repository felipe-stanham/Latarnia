#!/usr/bin/env bash
# T-0030 acceptance runner (docs/Tasks/T-0030.md ## Acceptance Criteria), local ENV=dev.
#   001-006 -> tests/cache/t30_check.py <n>  (real latarnia.main app + scratch Postgres DB)
#   007     -> t30_check.py 007diff (pre-existing tests unchanged vs BASE), then the full pytest
#              suite; the real-Caddy module must run (any skip in it is a failure).
# Usage: tests/cache/t30_run.sh [001 ...]
#   PY   interpreter (default: .venv/bin/python of the primary checkout).
#   SRC  code under test for 001-006 (default: src). Point it at a pre-T-0030 src/ as a
#        negative control: every one of 001-006 must FAIL there.
#   BASE git ref holding the pre-change tests for 007 (default: dev).
cd "$(dirname "$0")/../.." || exit 2
[ "${ENV:-dev}" = "dev" ] || { echo "ENV=$ENV refused (dev only)" >&2; exit 2; }
PRIMARY=$(cd "$(git rev-parse --git-common-dir)/.." && pwd)
PY=${PY:-$PRIMARY/.venv/bin/python}
SRC=${SRC:-src}
BASE=${BASE:-dev}
export ENV=dev PYTHONDONTWRITEBYTECODE=1
fails=0
for n in ${@:-001 002 003 004 005 006 007}; do
  if [ "$n" = 007 ]; then
    bad=0
    PYTHONPATH=src "$PY" tests/cache/t30_check.py 007diff "$BASE" || bad=1
    out=$(PYTHONPATH=src "$PY" -m pytest tests/ -q -p no:cacheprovider -rsfE 2>&1) || bad=1
    printf '%s\n' "$out" | grep -E '^(SKIPPED|FAILED|ERROR)|[0-9]+ (passed|failed)' | sed 's/^/  /'
    caddy=$(PYTHONPATH=src "$PY" -m pytest tests/integration/test_caddy_forward_auth.py -q -p no:cacheprovider -rs 2>&1) || bad=1
    printf '%s\n' "$caddy" | grep -E '^SKIPPED|[0-9]+ (passed|failed|skipped)' | sed 's/^/  caddy: /'
    printf '%s\n' "$caddy" | grep -q 'skipped' && bad=1
    [ $bad = 0 ] && echo "PASS t30-007" || { echo "FAIL t30-007"; fails=$((fails+1)); }
  else
    PYTHONPATH="$SRC" "$PY" tests/cache/t30_check.py "$n" || fails=$((fails+1))
  fi
done
[ "$fails" = 0 ] && echo "ALL PASS" || { echo "FAILED: $fails"; exit 1; }
