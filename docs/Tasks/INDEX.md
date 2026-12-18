# Tasks Index

| ID | Title | Status |
|----|-------|--------|
| [T-0001](T-0001.md) | Fix CPU temperature not displaying on dashboard | [DONE] |
| [T-0002](T-0002.md) | Carve `/api/*` and `/mcp/*` out of Caddy `forward_auth` | [DONE] |
| [T-0003](T-0003.md) | Redirect unauthenticated browsers to `/auth/login` in generated Caddyfile | [DONE] |
| [T-0004](T-0004.md) | Add `public_routes` manifest field + Caddyfile generator support | [DONE] |
| [T-0005](T-0005.md) | Second prd instance on Hetzner + multi-host prd deploy | [DONE] |
| [T-0006](T-0006.md) | Fix `_enroll_user` test helper — 3 red P-0010 integration tests | [DONE] |
| [T-0007](T-0007.md) | Commit `tests/cache/` — tester agent script cache | [DONE] |
| [T-0008](T-0008.md) | Reconcile P-0003 / P-0010 status drift in `docs/SYSTEM.md` | [DONE] |
| [T-0009](T-0009.md) | Close P-0003 — `[DONE]` with Scope 3 integration test waived | [DONE] |
| [T-0010](T-0010.md) | Dev-only TOTP bypass for browser test automation | [DONE] |
| [T-0011](T-0011.md) | `workflow_dispatch` escape hatch for the TST deploy | [DONE] |
| [T-0012](T-0012.md) | Stop backing up app runtime data on deploy; keep 2 snapshots | [DONE] |
| [T-0013](T-0013.md) | Template sync v0.3.0 + documentation housekeeping | [DONE] |
| [T-0014](T-0014.md) | Secret Manager leaves stale per-app secret files | [ ] |
| [T-0015](T-0015.md) | Dead app-count regression guard in both deploy workflows | [ ] |
| [T-0016](T-0016.md) | `pytest.ini` is inert; suite imports by alphabetical luck | [ ] |
| [T-0017](T-0017.md) | TST serves on its own domain (`home-tst.stanham.com`) at `:443` | [DONE] |
| [T-0018](T-0018.md) | Remove the decommissioned Hetzner prd host from workflow + docs | [DONE] |
| [T-0019](T-0019.md) | App tiles show why an App is in warning or error | [DONE] |
| [T-0020](T-0020.md) | API docs move to the platform's `/docs` namespace, behind login | [DONE] |
| [T-0021](T-0021.md) | App API responses leak the App's Postgres password | [DONE] |
| [T-0022](T-0022.md) | Machine Token fixes — superuser 401 on `/api/apps/{id}`, same-second JWT collision | [DONE] |
| [T-0023](T-0023.md) | Per-App authorization — `/auth/verify` rejects role `none`; UI API proxy checks access and forwards identity | [DONE] |
| [T-0024](T-0024.md) | App names follow a safe pattern | [DONE] |
| [T-0025](T-0025.md) | A Machine Token cannot carry more than its owner's role | [DONE] |
| [T-0026](T-0026.md) | Streamlit config keys — remove `streamlit_port`, wire `streamlit_ttl_seconds` | [ ] |
| [T-0027](T-0027.md) | Health monitor probes every running Service App | [ ] |
| [T-0028](T-0028.md) | MCP Tool Index includes running Apps after a platform restart | [ ] |
| [T-0029](T-0029.md) | Remove dead MCP version-bump hook and Redis pub/sub leftovers | [ ] |
| [T-0030](T-0030.md) | A Machine Token never grants more than its owner's current role | [DONE] |
| [T-0031](T-0031.md) | Login limits failed attempts and records who logs in | [DONE] |
| [T-0032](T-0032.md) | Every platform API route checks the caller's role | [DONE] |
| [T-0033](T-0033.md) | The dashboard never renders App text as HTML; inactive user has no session; UI API proxy stays inside `/api/` | [DONE] |
| [T-0034](T-0034.md) | The minimal MCP example works with the current `mcp` library | [DONE] |
| [T-0035](T-0035.md) | Login attempts are recorded whatever the log level | [DONE] |
| [T-0036](T-0036.md) | Streamlit launch waits until the App answers, without blocking the platform | [IN PROGRESS] |
