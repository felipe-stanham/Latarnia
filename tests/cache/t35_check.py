"""T-0035 acceptance checks (docs/Tasks/T-0035.md), independent of the pytest suite.

The audit line (`auth_event=...`, logger `latarnia.auth.audit`, level INFO) must be written whatever
the root logger's level. Nothing is mocked: stores, TOTP provider and config are the ones
latarnia.main builds, on local dev Postgres (scratch DB, dropped on exit). The root level is set the
way the platform sets it: `logging.level` in a temp config.json, then the real `setup_logging()`.
Records are read from a handler on the ROOT logger (as the console and latarnia-main.log handlers
are); the audit logger itself is never touched (a handler or a level on it would pass without the fix).

001-005 run the auth router in-process (built a second time only to inject the limiter's clock).
006 runs latarnia.main itself under uvicorn in a child process (full lifespan, WARNING config,
redis db 15, Caddy pointed at /nonexistent and 127.0.0.1:1), cwd = a temp dir (no Apps discovered).

Negative control: point PYTHONPATH at a copy of src/ with the pre-T-0035 routes.py, or set
T35_CONTROL=notset (resets the audit logger to NOTSET after import, i.e. the old behaviour).
001-004 and 006 must FAIL there.

Usage: ENV=dev PYTHONPATH=src python tests/cache/t35_check.py <001|002|003|004|005|006|x05>
       python tests/cache/t35_check.py 007diff [BASE]   (static half of t35-007)
Exit 0 = PASS, 1 = FAIL, 2 = refused/usage/blocked.
"""
import base64
import io
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time

if os.environ.get("ENV", "dev") != "dev":
    print(f"ENV={os.environ['ENV']} refused (dev only)", file=sys.stderr)
    sys.exit(2)
os.environ["ENV"] = "dev"
os.environ["LATARNIA_JWT_SECRET"] = "t35-check-jwt-secret-0123456789-abcdef"
os.environ["LATARNIA_TOTP_ENC_KEY"] = base64.b64encode(b"t35-check-totp-key-0123456789abc").decode()

DB_NAME = "latarnia_platform_t35_check"
SRV_DB_NAME = "latarnia_platform_t35_check_srv"
AUDIT = "latarnia.auth.audit"
A, B, C = "203.0.113.1", "203.0.113.2", "203.0.113.3"
SRV_IP = "203.0.113.9"
SCRATCH = os.environ.get("T35_SCRATCH") or tempfile.gettempdir()
SCRIPT = os.path.abspath(__file__)


def check(ok, msg):
    print(f"  {'ok  ' if ok else 'FAIL'} {msg}")
    return bool(ok)


def eq(got, want, msg):
    return check(got == want, f"{msg}: {want!r}" if got == want else f"{msg}: want {want!r}, got {got!r}")


def write_config(tmp, level, **extra):
    for d in ("config", "data", "logs"):
        os.makedirs(os.path.join(tmp, d), exist_ok=True)
    cfg = {"process_manager": {"data_dir": f"{tmp}/data", "logs_dir": f"{tmp}/logs"},
           "redis": {"db": 15}, "logging": {"level": level}, **extra}
    with open(os.path.join(tmp, "config", "config.json"), "w") as f:
        json.dump(cfg, f)


class Capture(logging.Handler):
    """Handler with no level of its own, attached to the root logger."""

    def __init__(self):
        super().__init__(0)
        self.records = []

    def emit(self, r):
        self.records.append(r)


class Env:
    def __init__(self, level):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="t35_", dir=SCRATCH))
        os.chdir(self.tmp)
        write_config(self.tmp, level)
        import latarnia.main as main
        import latarnia.auth.routes as routes
        self.main = main
        print(f"  code under test: {os.path.dirname(main.__file__)}")
        if os.environ.get("T35_CONTROL") == "notset":
            logging.getLogger(AUDIT).setLevel(logging.NOTSET)
            print("  -- CONTROL: audit logger reset to NOTSET (pre-T-0035 behaviour)")
        print(f"  -- audit logger own level: {logging.getLevelName(logging.getLogger(AUDIT).level)}")
        self.pg, self.db = main.pg_client, main.auth_db
        if not self.pg.check_connectivity():
            print("BLOCKED: local dev Postgres not reachable")
            raise SystemExit(2)
        assert not main._dev_totp_bypass_enabled(), "dev TOTP bypass is on: every code would be accepted"
        self.db.db_name = DB_NAME
        if self.pg.database_exists(DB_NAME):
            self.pg.drop_database(DB_NAME)
        self.totp, self.users = main.totp_provider, main.user_store
        self.now = 5000.0

        # The real setup_logging(): basicConfig(level=logging.level) with a console and a file
        # handler on the root. stderr swapped first so the console handler writes into a buffer.
        root = logging.getLogger()
        assert not root.handlers, f"root already has handlers before setup_logging(): {root.handlers}"
        self.console, self._stderr = io.StringIO(), sys.stderr
        sys.stderr = self.console
        try:
            main.setup_logging()
        finally:
            sys.stderr = self._stderr
        assert root.level == getattr(logging, level), f"root level {root.level} after setup_logging()"
        assert logging.getLogger(AUDIT).handlers == [], "the audit logger has handlers of its own"
        self.cap = Capture()
        root.addHandler(self.cap)
        print(f"  -- root level {logging.getLevelName(root.level)} (from config logging.level via setup_logging), "
              f"handlers: {[type(h).__name__ for h in root.handlers]}")

        from fastapi import FastAPI
        from latarnia.auth.login_limiter import LoginLimiter
        assert self.db.initialize(), "scratch auth DB initialization failed"
        self.limiter = LoginLimiter.from_config(main.config_manager.config.auth, clock=lambda: self.now)
        self.app = FastAPI()
        self.app.include_router(routes.build_auth_router(
            self.db, self.users, main.session_store, self.totp, main.config_manager, role_store=main.role_store,
            jwt_auth=main.jwt_auth, token_store=main.token_store, login_limiter=self.limiter))
        self.admin = self.user("admin", su=True)

    def close(self):
        try:
            if self.pg.database_exists(DB_NAME):
                self.pg.drop_database(DB_NAME)
        finally:
            for h in list(logging.getLogger().handlers):
                logging.getLogger().removeHandler(h)
                h.close()
            os.chdir("/")
            shutil.rmtree(self.tmp, ignore_errors=True)

    def user(self, name, su=False, active=True):
        import pyotp
        u, token = self.users.create_user(name, is_superuser=su)
        secret = self.totp.ensure_credentials(u["id"], username=name)["secret"]
        if active:
            self.users.activate_user(u["id"])
        return {"id": str(u["id"]), "name": name, "totp": pyotp.TOTP(secret), "setup": token}

    def good(self, u):
        self.db.execute("UPDATE user_credentials SET credential_data = jsonb_set(credential_data, "
                        "'{last_totp_window}', '0'::jsonb) WHERE user_id = %s", (u["id"],))
        return u["totp"].now()

    def bad(self, u):
        t = time.time()
        near = {u["totp"].at(t + 30 * o) for o in range(-3, 5)}
        return next(c for c in ("482913", "111111", "222222", "333333") if c not in near)

    def client(self, ip):
        from fastapi.testclient import TestClient
        return TestClient(self.app, follow_redirects=False, client=(ip, 50000))

    def login(self, ip, name, code):
        return self.client(ip).post("/auth/login", data={"username": name, "code": code})

    def audit(self):
        return [r for r in self.cap.records if r.name == AUDIT]

    def file_text(self):
        for h in logging.getLogger().handlers:
            h.flush()
        with open(os.path.join(self.tmp, "logs", "latarnia-main.log")) as f:
            return f.read()

    # -- the attempts of the criteria
    def login_attempts(self):
        """A failed (A), a successful (B) and a blocked (C, after 5 failures) login."""
        u = self.admin
        st = [self.login(A, "admin", self.bad(u)).status_code, self.login(B, "admin", self.good(u)).status_code]
        st += [self.login(C, "admin", self.bad(u)).status_code for _ in range(5)]
        st.append(self.login(C, "admin", self.good(u)).status_code)
        ok = eq(st, [401, 303] + [401] * 5 + [429], "statuses: failed A, ok B, 5 failed C, blocked C")
        window = 15 * 60
        want = {"failed": f"auth_event=login result=failed reason=bad_code user=admin ip={A}",
                "ok": f"auth_event=login result=ok user=admin user_id={u['id']} ip={B}",
                "blocked": f"auth_event=login result=blocked reason=ip user=admin ip={C} retry_after={window}"}
        all_lines = ([want["failed"], want["ok"]] +
                     [f"auth_event=login result=failed reason=bad_code user=admin ip={C}"] * 5 + [want["blocked"]])
        return ok, want, all_lines

    def setup_attempts(self):
        carol = self.user("carol", active=False)
        at = self.client(A)
        st = [at.get(f"/auth/setup?token={carol['setup']}").status_code,
              at.post("/auth/setup?token=bogus-token-value-123", data={"code": "482913"}).status_code,
              at.post(f"/auth/setup?token={carol['setup']}", data={"code": self.good(carol)}).status_code]
        ok = eq(st, [200, 400, 303], "statuses: GET setup page, POST invalid token, POST valid token")
        lines = [f"auth_event=setup result=failed reason=invalid_token user=- ip={A}",
                 f"auth_event=setup result=ok user=carol user_id={carol['id']} ip={A}"]
        return ok, lines


def login_lines_check(e):
    """t35-001 / t35-002 body."""
    before = len(e.audit())
    ok, want, all_lines = e.login_attempts()
    recs = e.audit()[before:]
    msgs = [r.getMessage() for r in recs]
    for result, line in want.items():
        ok &= eq(msgs.count(line), 1, f"root handler got the result={result} line once")
    ok &= eq(msgs, all_lines, "all audit lines at the root handler, in order")
    ok &= eq({logging.getLevelName(r.levelno) for r in recs}, {"INFO"}, "level of the audit records")
    # Supplementary: the real console and file handlers of setup_logging() got them too.
    text, con = e.file_text(), e.console.getvalue()
    for name, t in (("latarnia-main.log", text), ("console", con)):
        ok &= check(all(t.count(l) == 1 for l in want.values()), f"{name}: failed/ok/blocked lines once each")
    return ok


def t001(e):
    return login_lines_check(e)


def t002(e):
    return login_lines_check(e)


def t003(e):
    before = len(e.audit())
    ok, want = e.setup_attempts()
    recs = e.audit()[before:]
    ok &= eq([r.getMessage() for r in recs], want, "root handler got one auth_event=setup line per POST")
    ok &= eq({logging.getLevelName(r.levelno) for r in recs}, {"INFO"}, "level of the audit records")
    con, text = e.console.getvalue(), e.file_text()
    ok &= check(all(con.count(l) == 1 and text.count(l) == 1 for l in want),
                "console and latarnia-main.log: both setup lines once each")
    return ok


def other_info(e, start):
    return [r for r in e.cap.records[start:] if r.name.startswith("latarnia.") and r.name != AUDIT
            and r.levelno < logging.WARNING]


def t004(e):
    start = len(e.cap.records)
    r = e.login(B, "admin", e.good(e.admin))
    ok = eq(r.status_code, 303, "successful login")
    ok &= eq([x.getMessage() for x in e.audit() if x in e.cap.records[start:]],
             [f"auth_event=login result=ok user=admin user_id={e.admin['id']} ip={B}"],
             "the audit line reached the root handler")
    others = other_info(e, start)
    ok &= eq([f"{x.name}: {x.getMessage()}" for x in others], [], "INFO lines of other latarnia.* loggers at the handler")
    ok &= check("Created session for user" not in e.console.getvalue() + e.file_text(),
                "'Created session for user' in neither console nor latarnia-main.log")
    # Control: the same login does log other INFO lines once the root is at INFO.
    logging.getLogger().setLevel(logging.INFO)
    start = len(e.cap.records)
    e.login(B, "admin", e.good(e.admin))
    logging.getLogger().setLevel(logging.WARNING)
    ok &= check(any("Created session for user" in x.getMessage() for x in other_info(e, start)),
                "control: at root INFO the same login writes 'Created session for user ...'")
    return ok


def t005(e):
    before = len(e.audit())
    ok, _want, login_lines = e.login_attempts()
    ok2, setup_lines = e.setup_attempts()
    ok &= ok2
    want = login_lines + setup_lines
    recs = e.audit()[before:]
    # Exact list equality: one record per attempt, so no duplicate and none missing.
    ok &= eq([r.getMessage() for r in recs], want, f"{len(want)} attempts -> {len(want)} audit records, in order")
    con, text = e.console.getvalue(), e.file_text()
    for name, t in (("console", con), ("latarnia-main.log", text)):
        got = [l for l in t.splitlines() if "auth_event=" in l]
        ok &= eq(len(got), len(want), f"{name}: number of auth_event lines")
        ok &= check(all(l.endswith(w) for l, w in zip(got, want)), f"{name}: each attempt's line once, in order")
    return ok


# ---------------------------------------------------------------- t35-006: uvicorn

def serve(port, db):
    """Child: latarnia.main under uvicorn, real lifespan and setup_logging()."""
    import uvicorn
    import latarnia.main as main
    if os.environ.get("T35_CONTROL") == "notset":
        logging.getLogger(AUDIT).setLevel(logging.NOTSET)
    main.auth_db.db_name = db
    main.caddy_manager.admin_url = "http://127.0.0.1:1"
    main.caddy_manager.main_caddyfile = "/nonexistent/Caddyfile"
    uvicorn.run(main.app, host="127.0.0.1", port=port, log_level="info")


def reachable(host, port):
    try:
        with socket.create_connection((host, port), timeout=1):
            return True
    except OSError:
        return False


def server_check(level, attempts):
    """Start the platform at `level`, run `attempts(http)`, return (ok, console text, log file text)."""
    import httpx
    from latarnia.core.config import ConfigManager
    from latarnia.core.pg_client import PgClient
    tmp = os.path.realpath(tempfile.mkdtemp(prefix="t35_srv_", dir=SCRATCH))
    write_config(tmp, level)
    from pathlib import Path
    cfg = ConfigManager(config_path=Path(tmp) / "config" / "config.json")
    cfg.load_config()
    pg = PgClient(cfg)
    if not pg.check_connectivity():
        print("BLOCKED: local dev Postgres not reachable")
        raise SystemExit(2)
    if not reachable(cfg.config.redis.host, cfg.config.redis.port):
        print("BLOCKED: Redis not reachable (the lifespan would try to start it)")
        raise SystemExit(2)
    if pg.database_exists(SRV_DB_NAME):
        pg.drop_database(SRV_DB_NAME)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    console_path = os.path.join(tmp, "console.out")
    out = open(console_path, "w+")
    proc, http, ok = None, None, False
    try:
        proc = subprocess.Popen([sys.executable, SCRIPT, "serve", str(port), SRV_DB_NAME], cwd=tmp,
                                stdout=out, stderr=out, env={**os.environ, "PYTHONUNBUFFERED": "1"})
        http = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=15)
        for _ in range(150):
            assert proc.poll() is None, "server exited: " + open(console_path).read()[-1500:]
            try:
                http.get("/auth/login")
                break
            except httpx.TransportError:
                time.sleep(0.2)
        else:
            raise AssertionError("server did not start")
        print(f"  -- uvicorn latarnia.main:app, pid {proc.pid}, port {port}, cwd {tmp}, logging.level={level}")
        ok = attempts(http)
        time.sleep(0.5)
    finally:
        if http is not None:
            http.close()
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(20)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            print(f"  -- server stopped (exit {proc.returncode})")
        out.close()
        con = open(console_path).read()
        log_path = os.path.join(tmp, "logs", "latarnia-main.log")
        text = open(log_path).read() if os.path.exists(log_path) else ""
        if pg.database_exists(SRV_DB_NAME):
            pg.drop_database(SRV_DB_NAME)
        print(f"  -- scratch DB {SRV_DB_NAME} dropped: {not pg.database_exists(SRV_DB_NAME)}")
        shutil.rmtree(tmp, ignore_errors=True)
    return ok, con, text


def t006(_e=None):
    want = f"auth_event=login result=failed reason=unknown_user user=nobody ip={SRV_IP}"

    def attempts(http):
        r = http.post("/auth/login", data={"username": "nobody", "code": "000000"},
                      headers={"X-Forwarded-For": SRV_IP})
        return eq(r.status_code, 401, "failed login over HTTP")

    ok, con, text = server_check("WARNING", attempts)
    for name, t in (("console", con), ("latarnia-main.log", text)):
        lines = [l for l in t.splitlines() if "auth_event=" in l]
        ok &= eq(len(lines), 1, f"{name}: auth_event lines")
        ok &= eq(t.count(want), 1, f"{name}: the failed-login line with ip={SRV_IP}")
        if lines:
            print(f"       | {lines[0]}")
        ok &= check(lines and " INFO " in lines[0] and "[latarnia.auth.audit]" in lines[0],
                    f"{name}: line carries level INFO and logger name")
        ok &= check("Starting Latarnia main application" not in t,
                    f"{name}: platform really at WARNING (startup INFO line absent)")
    ok &= check(len(text) > 0, f"latarnia-main.log exists and is not empty ({len(text)} chars)")
    ok &= check("Traceback" not in con, "no traceback in server output")
    return ok


def x05(_e=None):
    """Extra (no criterion of its own): t35-005 end to end, platform under uvicorn at INFO."""
    def attempts(http):
        st = [http.post("/auth/login", data={"username": "nobody", "code": "000000"},
                        headers={"X-Forwarded-For": f"198.51.100.{i}"}).status_code for i in (1, 2, 3)]
        return eq(st, [401] * 3, "3 failed logins from 3 IPs")

    ok, con, text = server_check("INFO", attempts)
    for name, t in (("console", con), ("latarnia-main.log", text)):
        for i in (1, 2, 3):
            ok &= eq(t.count(f"user=nobody ip=198.51.100.{i}"), 1, f"{name}: line for 198.51.100.{i}")
        ok &= check("Starting Latarnia main application" in t, f"{name}: platform at INFO (startup line present)")
    return ok


# ---------------------------------------------------------------- t35-007 static half

def t007diff(base):
    """Every test function that exists in BASE keeps exactly the same assert statements."""
    import ast
    os.chdir(os.path.dirname(os.path.dirname(os.path.dirname(SCRIPT))))

    def git(*a):
        return subprocess.run(["git", *a], capture_output=True, text=True, check=True).stdout

    def funcs(src):
        return {n.name: n for n in ast.walk(ast.parse(src)) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}

    def asserts(fn):
        return [ast.dump(n) for n in ast.walk(fn) if isinstance(n, ast.Assert)]

    ok = True
    changed_files = [p for p in git("diff", "--name-only", base, "--", "tests/").split() if not p.startswith("tests/cache/")]
    ok &= check(True, f"test files changed vs {base} (excl. tests/cache): {changed_files or 'none'}")
    for path in changed_files:
        try:
            b = funcs(git("show", f"{base}:{path}"))
        except subprocess.CalledProcessError:
            continue  # new file
        c = funcs(open(path).read())
        gone = [n for n in b if n not in c]
        ok &= check(not gone, f"{path}: no {base} function removed ({gone or 'none'})")
        diff_asserts = [n for n in b if n in c and asserts(b[n]) != asserts(c[n])]
        ok &= check(not diff_asserts, f"{path}: functions whose asserts changed: {diff_asserts or 'none'}")
        other = [n for n in b if n in c and asserts(b[n]) == asserts(c[n]) and ast.dump(b[n]) != ast.dump(c[n])]
        print(f"  info {path}: {base} functions changed outside their asserts: {other or 'none'}")
    return ok


def main():
    arg = sys.argv[1] if len(sys.argv) > 1 else ""
    if arg == "serve":
        return serve(int(sys.argv[2]), sys.argv[3])
    if arg == "007diff":
        ok = t007diff(sys.argv[2] if len(sys.argv) > 2 else "dev")
        print(f"{'PASS' if ok else 'FAIL'} t35-007 (static: existing tests' assertions unchanged)")
        return 0 if ok else 1
    levels = {"001": "WARNING", "002": "ERROR", "003": "WARNING", "004": "WARNING", "005": "INFO"}
    fn = globals().get(arg if arg.startswith("x") else f"t{arg}")
    if len(sys.argv) != 2 or not callable(fn):
        print(__doc__)
        return 2
    e = None
    try:
        if arg in levels:
            e = Env(levels[arg])
            ok = fn(e)
        else:
            ok = fn()
    except (AssertionError, IndexError, KeyError) as exc:
        ok = check(False, f"{type(exc).__name__}: {exc}")
    finally:
        if e is not None:
            e.close()
    print(f"{'PASS' if ok else 'FAIL'} t35-{arg}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
