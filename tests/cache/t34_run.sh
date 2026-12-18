#!/usr/bin/env bash
# T-0034 acceptance runner (docs/Tasks/T-0034.md ## Acceptance Criteria), local ENV=dev.
#   001 test_mcp_sse_session_no_errors -> regression_core.py test_mcp_sse_session_no_errors
#   002 example_tools_callable         -> t34_check.py
#   003 regression_core                -> regression_core.py (all entries)
# Everything is imported from this checkout (PYTHONPATH=its src), never from the primary one.
# Usage: bash tests/cache/t34_run.sh [001 ...]
#   PY  interpreter (default: .venv/bin/python of the primary checkout).
cd "$(dirname "$0")/../.." || exit 2
[ "${ENV:-dev}" = "dev" ] || { echo "ENV=$ENV refused (dev only)" >&2; exit 2; }
PRIMARY=$(cd "$(git rev-parse --git-common-dir)/.." && pwd)
PY=${PY:-$PRIMARY/.venv/bin/python}
export ENV=dev PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$PWD/src"
# config/config.json is gitignored, so a worktree has none and the platform falls back to
# /opt/latarnia, which test_linger_warning_on_startup cannot create on a dev machine. The data
# and log paths therefore point at a temporary folder here (only empty folders are made in it).
TMP=$(mktemp -d)
export LATARNIA_PROCESS_MANAGER="{\"data_dir\":\"$TMP/data\",\"logs_dir\":\"$TMP/logs\"}"
fails=0
for n in ${@:-001 002 003}; do
  case $n in
    001) "$PY" tests/cache/regression_core.py test_mcp_sse_session_no_errors 2>/dev/null ;;
    002) "$PY" tests/cache/t34_check.py ;;
    003) "$PY" tests/cache/regression_core.py 2>/dev/null ;;
    *) echo "unknown check $n" >&2; false ;;
  esac && echo "PASS t34-$n" || { echo "FAIL t34-$n"; fails=$((fails+1)); }
done
[ "$fails" = 0 ] && echo "ALL PASS" || { echo "FAILED: $fails"; exit 1; }
