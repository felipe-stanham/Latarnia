#!/usr/bin/env bash
# T-0036 acceptance runner (docs/Tasks/T-0036.md ## Acceptance Criteria), local ENV=dev only.
#   001-006 -> tests/cache/t36_check.py <n> (independent of tests/unit/test_streamlit_launch.py:
#              real Popen through a python3 shim on PATH, routes under a real uvicorn), then the
#              matching tests in tests/unit/test_streamlit_launch.py.
#   x06     -> negative control, no entry in the task (so no .hash): 006 with asyncio.to_thread
#              replaced by a direct call (the route before T-0036). Its checks must FAIL.
#   007     -> browser_under_load: N_LOAD (default 4) busy-loop processes for the whole run, then
#              RUNS (default 3) x `BASE=ee4db79 bash tests/cache/t33_run.sh 010`; launch_streamlit
#              must pass in every run. The busy loops are killed by pid on exit. Needs Redis db 11
#              empty and ports 8170-8189 free (checked before and after).
#              The criterion's second half (full tests/cache/regression_suite.sh -> t33 010 passes)
#              needs the dev server on :8000 and is run separately (see the T-0036 test report).
#   008     -> existing tests unchanged vs BASE (default dev), the full pytest suite, and
#              tests/cache/regression_core.py run with cwd = the primary checkout so that
#              latarnia.main reads the dev config/config.json (read only; it is gitignored and absent
#              in a worktree, where lifespan falls back to /opt/latarnia). Code = this tree's src.
# Usage: bash tests/cache/t36_run.sh [001 ... 006 x06 007 008 | hashes]
#   PY  interpreter (default: .venv/bin/python of the primary checkout)
# Spec hashes: tests/cache/t36_NNN.hash = sha256 of the whole criterion entry (first line + indented
# continuation lines) from T-0036.md: bash tests/cache/t36_run.sh hashes
cd "$(dirname "$0")/../.." || exit 2
[ "${ENV:-dev}" = "dev" ] || { echo "ENV=$ENV refused (dev only)" >&2; exit 2; }
PRIMARY=$(cd "$(git rev-parse --git-common-dir)/.." && pwd)
grep -qE '^ENV=dev' "$PRIMARY/.env" || { echo "$PRIMARY/.env is not ENV=dev: refused" >&2; exit 2; }
PY=${PY:-$PRIMARY/.venv/bin/python}
export ENV=dev PYTHONDONTWRITEBYTECODE=1
HERE=$PWD

if [ "${1:-}" = hashes ]; then
  "$PY" - <<'EOF'
import hashlib, re
from pathlib import Path
text = Path("docs/Tasks/T-0036.md").read_text().split("## Acceptance Criteria", 1)[1].split("\n## ", 1)[0]
for i, m in enumerate(re.finditer(r"^- \*\*([\w-]+) (\w+):\*\*.*(?:\n  .*)*", text, re.M), 1):
    h = hashlib.sha256(m.group(0).encode()).hexdigest()
    Path(f"tests/cache/t36_{i:03d}.hash").write_text(h + "\n")
    print(f"t36_{i:03d} {m.group(1)} {m.group(2)} {h}")
EOF
  exit 0
fi

fails=0
unit() {  # unit <pytest -k expression>
  out=$(PYTHONPATH=src "$PY" -m pytest tests/unit/test_streamlit_launch.py -q -p no:cacheprovider --no-cov -k "$1" 2>&1)
  rc=$?; printf '%s\n' "$out" | tail -1 | sed 's/^/  unit: /'; return $rc
}
precheck() {  # Redis db 11 empty, ports 8170-8189 free
  local bad=0 n
  n=$(redis-cli -n 11 dbsize 2>/dev/null); [ "$n" = 0 ] || { echo "  Redis db 11 not empty ($n)"; bad=1; }
  for p in $(seq 8170 8189); do
    lsof -nP -iTCP:$p -sTCP:LISTEN >/dev/null 2>&1 && { echo "  port $p in use"; bad=1; }
  done
  [ $bad = 0 ] && echo "  $1: Redis db 11 empty, ports 8170-8189 free"
  return $bad
}

for n in ${@:-001 002 003 004 005 006 x06 007 008}; do
  case $n in
    00[1-6])
      echo "== t36-$n"
      bad=0
      PYTHONPATH="$HERE/src" "$PY" tests/cache/t36_check.py "$n" || bad=1
      unit "t36_$n" || bad=1
      [ $bad = 0 ] || fails=$((fails+1)) ;;
    x06)
      echo "== t36-x06 negative control (expected: the 006 checks FAIL)"
      PYTHONPATH="$HERE/src" "$PY" tests/cache/t36_check.py x06; rc=$?
      [ $rc = 1 ] && echo "PASS t36-x06 (006 detects a blocking route)" || { echo "FAIL t36-x06 (rc=$rc)"; fails=$((fails+1)); } ;;
    007)
      echo "== t36-007 browser_under_load"
      precheck before || { echo "FAIL t36-007: machine not ready"; fails=$((fails+1)); continue; }
      LOAD_PIDS=()
      for _ in $(seq "${N_LOAD:-4}"); do "$PY" -c "while True: pass" & LOAD_PIDS+=($!); done
      trap 'kill "${LOAD_PIDS[@]}" 2>/dev/null' EXIT INT TERM
      echo "  load: ${#LOAD_PIDS[@]} busy loops, pids ${LOAD_PIDS[*]}"
      good=0 runs=${RUNS:-3}
      for i in $(seq "$runs"); do
        out=$(BASE=ee4db79 bash tests/cache/t33_run.sh 010 2>&1); rc=$?
        line=$(printf '%s\n' "$out" | grep -E '^\s+(ok|FAIL) +launch_streamlit' | tail -1)
        base=$(printf '%s\n' "$out" | grep -E 'before this task: ' | tail -1)
        echo "  run $i: rc=$rc ${line:-<no launch_streamlit line>} | $(uptime | sed 's/.*load averages*: //')"
        [ -n "$base" ] && echo "         $base"
        if [ $rc = 0 ] && printf '%s\n' "$line" | grep -qE '^\s+ok'; then good=$((good+1));
        else printf '%s\n' "$out" | sed 's/^/    | /' | tail -40; fi
      done
      kill "${LOAD_PIDS[@]}" 2>/dev/null; wait "${LOAD_PIDS[@]}" 2>/dev/null; trap - EXIT INT TERM
      echo "  load stopped (pids ${LOAD_PIDS[*]})"
      precheck after || fails=$((fails+1))
      [ $good = "$runs" ] && echo "PASS t36-007 browser_under_load ($good/$runs)" \
        || { echo "FAIL t36-007 browser_under_load ($good/$runs)"; fails=$((fails+1)); } ;;
    008)
      echo "== t36-008 suite"
      bad=0
      changed=$(git diff --name-only "${BASE:-dev}" -- tests/ ':!tests/cache/')
      [ -z "$changed" ] && echo "  ok   existing tests unchanged vs ${BASE:-dev}" || { echo "  FAIL existing tests changed: $changed"; bad=1; }
      out=$(PYTHONPATH=src "$PY" -m pytest tests/ -q -p no:cacheprovider --no-cov -rsfE 2>&1) || bad=1
      printf '%s\n' "$out" | grep -E '^(SKIPPED|FAILED|ERROR)|[0-9]+ (passed|failed)' | sed 's/^/  pytest: /'
      core=$(cd "$PRIMARY" && PYTHONPATH="$HERE/src" "$PY" "$HERE/tests/cache/regression_core.py" 2>/dev/null) || bad=1
      printf '%s\n' "$core" | grep -E '^FAIL|passed|failed' | sed 's/^/  core: /'
      [ $bad = 0 ] && echo "PASS t36-008 suite" || { echo "FAIL t36-008 suite"; fails=$((fails+1)); } ;;
    *) echo "unknown: $n" >&2; exit 2 ;;
  esac
done
[ "$fails" = 0 ] && echo "ALL PASS" || { echo "FAILED: $fails"; exit 1; }
