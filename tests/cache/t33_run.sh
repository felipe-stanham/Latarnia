#!/usr/bin/env bash
# T-0033 acceptance runner (docs/Tasks/T-0033.md ## Acceptance Criteria), local ENV=dev only.
#   001 test_ui_table_escapes              t33_check.py ui_table   (html.parser over the output)
#   002 test_ui_detail_escapes             t33_check.py ui_detail
#   003 test_ui_long_value_escapes         t33_check.py ui_long
#   004 test_ui_render_unchanged_for_plain_data  t33_check.py ui_plain (byte-compared with BASE's renderer)
#   005 test_proxy_segments                t33_live.py: real platform, raw HTTP, the App records what it gets
#   006 test_inactive_user_has_no_session  t33_live.py: real platform, real Postgres (is_active set in the DB)
#   007 test_dashboard_markup_is_tagged    t33_check.py static (test file + own mutations of the real page)
#   008 browser_payloads_inert             t33_live.py: real platform + real Chromium, P in every listed field
#   009 browser_negative_control           the same browser script against BASE (a temporary git worktree)
#   010 browser_still_works                t33_live.py: every listed interaction (also run on BASE, compared)
#   suite                                  full pytest suite + tests/cache/regression_core.py
# The real platform runs from a temp env root (tests/cache/t33_platform.py): own config, apps, logs,
# auth DB latarnia_platform_t33_{new,base}, Redis db 11 (must be empty), App ports 8170-8189.
# Usage: bash tests/cache/t33_run.sh [001 ... 010 suite]
#   PY    interpreter (default: .venv/bin/python of the primary checkout)
#   BASE  git ref of the code before this task (default: origin/dev)
# Spec hashes: tests/cache/t33_NNN.hash = sha256 of the whole criterion entry (its first line and
# its indented continuation lines), from T-0033.md: bash tests/cache/t33_run.sh hashes
cd "$(dirname "$0")/../.." || exit 2
[ "${ENV:-dev}" = "dev" ] || { echo "ENV=$ENV refused (dev only)" >&2; exit 2; }
PRIMARY=$(cd "$(git rev-parse --git-common-dir)/.." && pwd)
grep -qE '^ENV=dev' "$PRIMARY/.env" || { echo "$PRIMARY/.env is not ENV=dev: refused" >&2; exit 2; }
PY=${PY:-$PRIMARY/.venv/bin/python}
BASE=${BASE:-origin/dev}
export ENV=dev PYTHONDONTWRITEBYTECODE=1
NAMES=(x test_ui_table_escapes test_ui_detail_escapes test_ui_long_value_escapes
       test_ui_render_unchanged_for_plain_data test_proxy_segments test_inactive_user_has_no_session
       test_dashboard_markup_is_tagged browser_payloads_inert browser_negative_control browser_still_works)

if [ "${1:-}" = hashes ]; then
  "$PY" - <<'EOF'
import hashlib, re
from pathlib import Path
text = Path("docs/Tasks/T-0033.md").read_text().split("## Acceptance Criteria", 1)[1].split("\n## ", 1)[0]
entries = re.findall(r"^- \*\*(\w+):\*\*.*(?:\n  .*)*", text, re.M)
full = [m.group(0) for m in re.finditer(r"^- \*\*(\w+):\*\*.*(?:\n  .*)*", text, re.M)]
for i, e in enumerate(full, 1):
    h = hashlib.sha256(e.encode()).hexdigest()
    Path(f"tests/cache/t33_{i:03d}.hash").write_text(h + "\n")
    print(f"t33_{i:03d} {entries[i-1]} {h}")
EOF
  exit 0
fi

want=${*:-001 002 003 004 005 006 007 008 009 010 suite}
fails=0
judge() { "$PY" tests/cache/t33_live.py judge "$@" || fails=$((fails+1)); }
has() { [[ " $want " == *" $1 "* ]]; }

for n in 001 002 003 004 007; do
  has $n || continue
  case $n in 001) c=ui_table;; 002) c=ui_detail;; 003) c=ui_long;; 004) c=ui_plain;; 007) c=static;; esac
  echo "== t33-$n ${NAMES[10#$n]}"
  PYTHONPATH=src "$PY" tests/cache/t33_check.py "$c" "$BASE" || fails=$((fails+1))
done

live_new="" live_base=""
if has 005 || has 006 || has 008 || has 009 || has 010; then
  OUT=$(mktemp -d "${TMPDIR:-/tmp}/t33_run.XXXXXX")
  echo "== real platform, code under test (src)"
  SRC="$PWD/src" "$PY" tests/cache/t33_live.py new proxy inactive inert works > "$OUT/new.out" 2>&1
  grep -v '^RESULT ' "$OUT/new.out"
  BWT="$OUT/base"
  git worktree add --detach -q "$BWT" "$BASE" || { echo "cannot check out $BASE"; exit 2; }
  echo "== real platform, BASE $BASE ($(git -C "$BWT" rev-parse --short HEAD)), the code before this task"
  SRC="$BWT/src" "$PY" tests/cache/t33_live.py base proxy inactive inert works > "$OUT/base.out" 2>&1
  grep -v '^RESULT ' "$OUT/base.out"
  git worktree remove "$BWT" || echo "note: could not remove the BASE worktree $BWT"
  live_new="$OUT/new.out" live_base="$OUT/base.out"
fi
if has 005; then echo "== t33-005 ${NAMES[5]}"; judge proxy "$live_new" "$live_base"; fi
if has 006; then echo "== t33-006 ${NAMES[6]}"; judge inactive "$live_new" "$live_base"; fi
if has 008; then echo "== t33-008 ${NAMES[8]}"; judge inert "$live_new" "$live_base"; fi
if has 009; then echo "== t33-009 ${NAMES[9]}"; judge negative "$live_new" "$live_base"; fi
if has 010; then echo "== t33-010 ${NAMES[10]}"; judge works "$live_new" "$live_base"; fi
[ -n "$live_new" ] && rm -rf "$OUT"

if has suite; then
  echo "== suite: full pytest suite + regression_core.py"
  PYTHONPATH=src "$PY" tests/cache/t33_check.py suite || fails=$((fails+1))
  core=$(PYTHONPATH=src "$PY" tests/cache/regression_core.py 2>&1); rc=$?
  printf '%s\n' "$core" | grep -E '^(PASS|FAIL)|passed|failed' | tail -15 | sed 's/^/  core: /'
  [ $rc = 0 ] && echo "PASS regression_core" || { echo "FAIL regression_core"; fails=$((fails+1)); }
fi
[ "$fails" = 0 ] && echo "ALL PASS" || { echo "FAILED: $fails"; exit 1; }
