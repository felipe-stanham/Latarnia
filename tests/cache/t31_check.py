"""T-0031 acceptance checks (docs/Tasks/T-0031.md), independent of the pytest suite.

Failed logins are limited per IP and per username, every attempt leaves one audit line, and setup
tokens stay out of the logs. Nothing is mocked: the stores, the TOTP provider and the config are the
ones latarnia.main builds, on real local dev Postgres (scratch DB, dropped on exit). The auth router
is built a second time only to inject the limiter's clock; x01 runs latarnia.main itself, with its
own limiter and its full lifespan, under uvicorn in a separate process.
The working directory is a temp dir with its own config.json, so no App, log or data file of the
checkout is touched.

On pre-T-0031 code there is no limiter to inject: the checks run anyway and must FAIL.

Usage: ENV=dev PYTHONPATH=src python tests/cache/t31_check.py <001|...|024|x01|x02>
       python tests/cache/t31_check.py 025diff [BASE]   (static half of test_suite_green)
Exit 0 = PASS, 1 = FAIL, 2 = refused/usage/blocked (no Postgres).
"""
import base64
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time

if os.environ.get("ENV", "dev") != "dev":
    print(f"ENV={os.environ['ENV']} refused (dev only)", file=sys.stderr)
    sys.exit(2)
os.environ["ENV"] = "dev"
os.environ["LATARNIA_JWT_SECRET"] = "t31-check-jwt-secret-0123456789-abcdef"
os.environ["LATARNIA_TOTP_ENC_KEY"] = base64.b64encode(b"t31-check-totp-key-0123456789abc").decode()

DB_NAME = "latarnia_platform_t31_check"
A, B, C = "203.0.113.1", "203.0.113.2", "203.0.113.3"
MIN15 = 15 * 60
BLOCKED = "Too many attempts. Try again later."
REJECTED = "Invalid username or code."

NAMES = dict(enumerate("""ip_blocked_after_five_failures ip_unblocked_after_window other_ip_not_affected
user_blocked_across_ips single_ip_cannot_lock_out_known_ip known_ip_is_per_username
known_ip_still_has_ip_limit setup_marks_ip_known longer_block_wins username_variants_share_counter
unknown_user_same_response blocked_attempt_not_counted blocked_attempt_keeps_code_usable
existing_session_survives_block limiter_memory_capped invalid_usernames_share_key audit_ok
audit_failed_reasons audit_setup audit_no_injection audit_never_logs_code setup_token_redacted
other_access_lines_untouched filter_attached_once""".split(), 1))


def check(ok, msg):
    print(f"  {'ok  ' if ok else 'FAIL'} {msg}")
    return bool(ok)


def eq(got, want, msg):
    return check(got == want, f"{msg}: {want!r}" if got == want else f"{msg}: want {want!r}, got {got!r}")


def enter_tmp():
    tmp = os.path.realpath(tempfile.mkdtemp(prefix="t31_"))
    os.chdir(tmp)
    for d in ("config", "data", "logs"):
        os.mkdir(d)
    with open("config/config.json", "w") as f:
        json.dump({"process_manager": {"data_dir": f"{tmp}/data", "logs_dir": f"{tmp}/logs"},
                   "redis": {"db": 15}}, f)
    return tmp


class Capture(logging.Handler):
    def __init__(self):
        super().__init__(0)
        self.records = []

    def emit(self, r):
        self.records.append(r)


class Env:
    def __init__(self):
        import latarnia.main as main
        self.main = main
        print(f"  code under test: {os.path.dirname(main.__file__)}")
        self.pg, self.db = main.pg_client, main.auth_db
        if not self.pg.check_connectivity():
            print("BLOCKED: local dev Postgres not reachable")
            raise SystemExit(2)
        self.db.db_name = DB_NAME
        if self.pg.database_exists(DB_NAME):
            self.pg.drop_database(DB_NAME)
        self.totp, self.users = main.totp_provider, main.user_store
        assert not main._dev_totp_bypass_enabled(), "dev TOTP bypass is on: every code would be accepted"
        self.cookie = main.config_manager.config.auth.cookie_name
        self.now, self.limiter = 5000.0, None

    def local(self):
        """In-process app: the real router, with the limiter's clock injected."""
        from fastapi import FastAPI
        from latarnia.auth.routes import build_auth_router
        m, kw = self.main, {}
        assert self.db.initialize(), "scratch auth DB initialization failed"
        try:
            from latarnia.auth.login_limiter import LoginLimiter
            self.limiter = kw["login_limiter"] = LoginLimiter.from_config(
                m.config_manager.config.auth, clock=lambda: self.now)
        except ImportError:
            print("  -- no login_limiter module (pre-T-0031 code): running without a limiter")
        self.app = FastAPI()
        self.app.include_router(build_auth_router(
            self.db, self.users, m.session_store, self.totp, m.config_manager, role_store=m.role_store,
            jwt_auth=m.jwt_auth, token_store=m.token_store, **kw))
        self.cap = Capture()
        logging.getLogger().addHandler(self.cap)
        logging.getLogger().setLevel(logging.DEBUG)
        self.admin = self.user("admin", su=True)
        return self

    def close(self):
        if self.pg.database_exists(DB_NAME):
            self.pg.drop_database(DB_NAME)

    # -- users and codes
    def user(self, name, su=False, active=True):
        import pyotp
        u, token = self.users.create_user(name, is_superuser=su)
        secret = self.totp.ensure_credentials(u["id"], username=name)["secret"]
        if active:
            self.users.activate_user(u["id"])
        return {"id": str(u["id"]), "name": name, "totp": pyotp.TOTP(secret), "setup": token}

    def good(self, u):
        """A valid code; the replay marker is rewound so one user can log in repeatedly."""
        self.db.execute("UPDATE user_credentials SET credential_data = jsonb_set(credential_data, "
                        "'{last_totp_window}', '0'::jsonb) WHERE user_id = %s", (u["id"],))
        return u["totp"].now()

    def bad(self, u):
        t = time.time()
        near = {u["totp"].at(t + 30 * o) for o in range(-3, 5)}
        return next(c for c in ("482913", "111111", "222222", "333333") if c not in near)

    def window(self, u):
        return self.db.query_one("SELECT credential_data->>'last_totp_window' w FROM user_credentials "
                                 "WHERE user_id = %s", (u["id"],))["w"]

    # -- requests
    def client(self, ip):
        from fastapi.testclient import TestClient
        return TestClient(self.app, follow_redirects=False, client=(ip, 50000), raise_server_exceptions=False)

    def login(self, ip, name, code, path="/auth/login"):
        return self.client(ip).post(path, data={"username": name, "code": code})

    def fail(self, ip, u, n):
        got = [self.login(ip, u["name"], self.bad(u)).status_code for _ in range(n)]
        return eq(got, [401] * n, f"{n} wrong codes for {u['name']} from {ip}")

    def fail_user_20(self, u):
        ok = True
        for i in range(5):
            ok &= self.fail(f"198.51.100.{i + 1}", u, 4)
        return ok

    def ok_login(self, ip, u, msg="correct code"):
        r = self.login(ip, u["name"], self.good(u))
        return check(r.status_code == 303 and self.cookie in r.cookies,
                     f"{msg} for {u['name']} from {ip} -> 303 + session cookie (got {r.status_code}, "
                     f"cookie={self.cookie in r.cookies})")

    def blocked(self, r, what):
        ra = r.headers.get("Retry-After", "")
        return check(r.status_code == 429 and BLOCKED in r.text and ra.isdigit() and int(ra) > 0
                     and "set-cookie" not in r.headers,
                     f"{what} -> 429, message, Retry-After > 0, no cookie "
                     f"(got {r.status_code}, Retry-After={ra or None}, set-cookie={'set-cookie' in r.headers})")

    def blocked_login(self, ip, u, what="correct code"):
        return self.blocked(self.login(ip, u["name"], self.good(u)), f"{what} for {u['name']} from {ip}")

    def advance(self, s):
        self.now += s
        print(f"  -- clock +{s} s")

    # -- logs
    def audit(self):
        return [r.getMessage() for r in self.cap.records if r.name == "latarnia.auth.audit"]

    def all_text(self):
        f = logging.Formatter("%(levelname)s %(name)s %(message)s")
        return "\n".join(f"{f.format(r)} {r.args!r}" for r in self.cap.records)

    def table(self, word):
        t = [v for k, v in vars(self.limiter).items() if word in k and isinstance(v, dict)] if self.limiter else []
        assert len(t) == 1, f"no single limiter table matching {word!r} (pre-T-0031 code?)"
        return t[0]


def t001(e):
    ok = e.fail(A, e.admin, 5)
    return ok & e.blocked_login(A, e.admin)


def t002(e):
    ok = e.fail(A, e.admin, 5) & e.blocked_login(A, e.admin, "control, before the window ends: correct code")
    e.advance(MIN15 + 1)
    return ok & e.ok_login(A, e.admin)


def t003(e):
    ok = e.fail(A, e.admin, 5) & e.blocked_login(A, e.admin, "control: correct code")
    return ok & e.ok_login(B, e.admin)


def t004(e):
    ok = e.fail_user_20(e.admin) & e.blocked_login(C, e.admin, "correct code from a sixth IP,")
    return ok & check("reason=user" in e.audit()[-1], f"audit: {e.audit()[-1]}")


def t005(e):
    ok = e.ok_login(B, e.admin)
    for i in range(4):
        ok &= e.fail(A, e.admin, 5)
        e.advance(MIN15 + 1)
    return ok & e.ok_login(B, e.admin) & e.blocked_login(C, e.admin)


def t006(e):
    carol = e.user("carol")
    ok = e.ok_login(B, carol) & e.fail_user_20(e.admin) & e.blocked_login(B, e.admin)
    ok &= check("reason=user" in e.audit()[-1], f"audit: {e.audit()[-1]}")
    return ok & e.ok_login(B, carol, "control: B is not blocked as an IP; correct code")


def t007(e):
    ok = e.ok_login(B, e.admin) & e.fail(B, e.admin, 5) & e.blocked_login(B, e.admin)
    return ok & check(" reason=ip " in e.audit()[-1], f"audit: {e.audit()[-1]}")


def t008(e):
    dave = e.user("dave", active=False)
    r = e.client(B).post(f"/auth/setup?token={dave['setup']}", data={"code": e.good(dave)})
    ok = eq(r.status_code, 303, "dave completes setup from B")
    return ok & e.fail_user_20(dave) & e.blocked_login(C, dave, "control, unknown IP: correct code") & e.ok_login(B, dave)


def t009(e):
    assert e.limiter, "no limiter (pre-T-0031 code)"
    lim, ok = e.limiter, True
    for i in range(20):                      # username at its limit: waits ~24 h
        lim.record_failure(f"198.51.100.{i}", "u1")
    for _ in range(5):                       # A at its IP limit through another username
        lim.record_failure(A, "other")
    ok &= eq(tuple(lim.check(A, "other")), ("ip", 900), "IP limit alone")
    ok &= eq(tuple(lim.check(C, "u1")), ("user", 86400), "username limit alone")
    ok &= eq(tuple(lim.check(A, "u1")), ("user", 86400), "both, username waits longer")
    e.advance(86400 - 100)                   # username now waits 100 s
    for _ in range(5):
        lim.record_failure(A, "other")
    ok &= eq(tuple(lim.check(C, "u1")), ("user", 100), "username limit alone, later")
    return ok & eq(tuple(lim.check(A, "u1")), ("ip", 900), "both, IP waits longer")


def t010(e):
    ok = True
    for n, name in enumerate(["Admin"] * 7 + ["ADMIN"] * 7 + [" admin "] * 6):
        r = e.login(f"198.51.100.{n // 4 + 1}", name, e.bad(e.admin))
        ok &= r.status_code == 401
    check(ok, "7 x 'Admin', 7 x 'ADMIN', 6 x ' admin ' from 5 IPs -> all 401")
    ok &= e.blocked_login(C, e.admin)
    return ok & eq({k: len(v) for k, v in e.table("user").items()}, {"admin": 20}, "username table")


def t011(e):
    ok = True
    runs = {}
    for ip, name in ((A, "nobody"), (B, "admin")):
        rs = [e.login(ip, name, e.bad(e.admin), "/auth/login?next=/apps/x/") for _ in range(6)]
        runs[name] = [(r.status_code, r.text, r.headers.get("Retry-After"), sorted(r.headers)) for r in rs]
        ok &= eq([x[0] for x in runs[name]], [401] * 5 + [429], f"statuses for {name}")
    ok &= check(all(REJECTED in x[1] for x in runs["nobody"][:5]) and BLOCKED in runs["nobody"][5][1], "messages")
    ok &= check("next=" in runs["nobody"][5][1], "429 page keeps next")
    return ok & check(runs["nobody"] == runs["admin"], "status, body, Retry-After and header names identical for both")


def t012(e):
    ok = e.fail(A, e.admin, 5)
    waits = []
    for _ in range(9):
        e.now += 90
        waits.append(e.login(A, "admin", e.bad(e.admin)).headers.get("Retry-After"))
    ok &= eq(waits, [str(900 - 90 * i) for i in range(1, 10)], "Retry-After of attempts sent every 90 s while blocked")
    e.now += 91
    return ok & e.ok_login(A, e.admin, "901 s after the failures: correct code")


def t013(e):
    ok = e.fail(A, e.admin, 5)
    code = e.good(e.admin)
    before = e.window(e.admin)
    ok &= e.blocked(e.login(A, "admin", code), "correct code while blocked")
    ok &= eq(e.window(e.admin), before, "last_totp_window")
    r = e.login(B, "admin", code)
    return ok & eq(r.status_code, 303, "the same code, from B, is still usable") & check(
        int(e.window(e.admin)) > int(before), "control: that login moved last_totp_window")


def t014(e):
    r = e.login(B, "admin", e.good(e.admin))
    tok = r.cookies[e.cookie]
    ok = e.fail_user_20(e.admin) & e.blocked_login(C, e.admin, "control: correct code")
    for ip in (B, C):
        r = e.client(ip).get("/auth/verify", headers={"Cookie": f"{e.cookie}={tok}"})
        ok &= eq(r.status_code, 200, f"GET /auth/verify with the earlier session from {ip}")
    return ok & eq(e.client(B).get("/auth/verify").status_code, 401, "control: no session")


def t015(e):
    assert e.limiter, "no limiter (pre-T-0031 code)"
    lim = e.limiter
    for i in range(10001):
        lim.record_failure(f"ip{i}", f"user{i}")
        lim.record_success(f"ip{i}", f"user{i}")
    ok = True
    for w in ("user", "ip", "known"):
        t = e.table(w)
        ok &= eq(len(t), 10000, f"{w} table size after 10,001 keys")
        ok &= check("user10000" in str(list(t)[-1]) or "ip10000" in str(list(t)[-1]), f"{w}: newest key kept")
        ok &= check(list(t)[0] in ("user1", "ip1", ("user1", "ip1"), ("ip1", "user1")), f"{w}: oldest key evicted")
    for _ in range(50):
        lim.record_failure(A, "many")
    return ok & eq((len(e.table("user")["many"]), len(e.table("ip")[A])), (20, 5), "timestamps kept per key after 50 failures")


def t016(e):
    ok = True
    for ch in "xy":
        ok &= eq(e.login(A, ch * 100000, "482913").status_code, 401, f"login as '{ch}' x 100,000")
    ok &= eq({k: len(v) for k, v in e.table("user").items()}, {"<invalid>": 2}, "username table")
    return ok & check(max(len(l) for l in e.all_text().splitlines()) < 5000, "no log record holds the huge string")


def t017(e):
    ok = e.ok_login("203.0.113.7", e.admin)
    return ok & eq(e.audit(), [f"auth_event=login result=ok user=admin user_id={e.admin['id']} ip=203.0.113.7"],
                   "audit lines") & check("Created session for user" in e.all_text(), "'Created session for user' line kept")


def t018(e):
    idle = e.user("idle", active=False)
    r = [e.login(A, "nobody", "482913"), e.login(A, "idle", e.good(idle)), e.login(A, "admin", e.bad(e.admin))]
    ok = eq([x.status_code for x in r], [401] * 3, "unknown, inactive (with its valid code), wrong code")
    ok &= check(len({x.text for x in r}) == 1 and REJECTED in r[0].text, "same body in the three responses")
    want = [f"auth_event=login result=failed reason={x} user={u} ip={A}" for x, u in
            (("unknown_user", "nobody"), ("inactive_user", "idle"), ("bad_code", "admin"))]
    ok &= eq(e.audit(), want, "audit lines")
    code = e.good(e.admin)
    e.login(B, "admin", code)
    r = e.login(B, "admin", code)
    return ok & check(r.status_code == 401 and "reason=bad_code" in (e.audit() or [""])[-1], "replayed code -> 401, bad_code")


def t019(e):
    carol, bogus = e.user("carol", active=False), "bogus-token-value-123"
    post = lambda tok, code: e.client(A).post(f"/auth/setup?token={tok}", data={"code": code}).status_code
    bad = e.bad(carol)
    ok = eq([post(bogus, "482913"), post(carol["setup"], bad), post(carol["setup"], e.good(carol))],
            [400, 400, 303], "unknown token, wrong code, valid code")
    ok &= eq(e.audit(), [f"auth_event=setup result=failed reason=invalid_token user=- ip={A}",
                         f"auth_event=setup result=failed reason=bad_code user=carol ip={A}",
                         f"auth_event=setup result=ok user=carol user_id={carol['id']} ip={A}"], "audit lines")
    ours = "\n".join(r.getMessage() for r in e.cap.records if r.name.startswith("latarnia"))
    ok &= check(carol["setup"] not in ours and bogus not in ours, "neither token in any latarnia.* record")
    ok &= check("Completed setup for user carol" in ours, "'Completed setup for user' line kept")
    n = len(e.audit())
    r = e.client(A).post("/auth/setup", data={"code": "482913"})
    return ok & check(r.status_code == 303 and len(e.audit()) == n, "POST /auth/setup without a token -> redirect, no line")


def t020(e):
    ok = True
    for evil in ("x\nauth_event=login result=ok", "x\r\nauth_event=login result=ok", "x auth_event=login", "admin\nx",
                 "a b", "x\x1b[2K"):
        n = len(e.audit())
        st = e.login(f"198.51.100.{n + 1}", evil, "482913").status_code
        new = e.audit()[n:]
        ok &= eq((st, new), (401, [f"auth_event=login result=failed reason=unknown_user user=<invalid> ip=198.51.100.{n + 1}"]),
                 f"username {evil!r}")
    return ok & check(not any(l.startswith("auth_event=") for l in e.all_text().splitlines()), "no forged line in the formatted log")


def t021(e):
    assert e.bad(e.admin) == "482913", "482913 happens to be a valid code now: run again"
    ok = eq(e.login(A, "admin", "482913").status_code, 401, "failed login with code 482913")
    ok &= check("reason=bad_code" in (e.audit() or [""])[-1], f"the attempt was logged: {(e.audit() or [None])[-1]}")
    return ok & check("482913" not in e.all_text(), f"482913 in none of {len(e.cap.records)} records (all loggers, DEBUG, message and args)")


def access_line(e, path):
    """What uvicorn's own formatter writes once the real setup_logging() has run."""
    from uvicorn.logging import AccessFormatter
    e.main.setup_logging()
    lg, cap = logging.getLogger("uvicorn.access"), Capture()
    lg.addHandler(cap)
    lg.setLevel(logging.INFO)
    lg.info('%s - "%s %s HTTP/%s" %d', "203.0.113.7:51000", "GET", path, "1.1", 200)
    lg.removeHandler(cap)
    assert len(cap.records) == 1, "the access record was dropped"
    return AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s', use_colors=False).format(cap.records[0])


def t022(e):
    out = access_line(e, "/auth/setup?token=abc123")
    return eq(out, '203.0.113.7:51000 - "GET /auth/setup?token=*** HTTP/1.1" 200 OK', "formatted access line")


def t023(e):
    ok = eq(access_line(e, "/api/apps?status=pending"),
            '203.0.113.7:51000 - "GET /api/apps?status=pending HTTP/1.1" 200 OK', "formatted access line")
    return ok & check("token=***" in access_line(e, "/auth/setup?token=abc123"), "control: the filter is active on this logger")


def t024(e):
    e.main.setup_logging()
    e.main.setup_logging()
    return eq([type(f).__name__ for f in logging.getLogger("uvicorn.access").filters], ["SetupTokenFilter"],
              "filters on uvicorn.access after two setup_logging()")


# ---------------------------------------------------------------- extra checks

def serve(port):
    """Child process of x01/x02: latarnia.main under uvicorn, real lifespan and setup_logging()."""
    import uvicorn
    import latarnia.main as main
    main.auth_db.db_name = DB_NAME
    main.caddy_manager.admin_url = "http://127.0.0.1:1"         # never touch a running Caddy
    main.caddy_manager.main_caddyfile = "/nonexistent/Caddyfile"
    uvicorn.run(main.app, host="127.0.0.1", port=port, log_level="info")


class Server:
    def __init__(self, e):
        self.e = e

    def __enter__(self):
        import socket
        import subprocess
        import httpx
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.out = open("server.out", "w+")
        self.proc = subprocess.Popen([sys.executable, SCRIPT, "serve", str(port)], stdout=self.out, stderr=self.out)
        self.http = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=15)
        for _ in range(150):
            assert self.proc.poll() is None, "server exited: " + open("server.out").read()[-1500:]
            try:
                self.http.get("/auth/login")
                break
            except httpx.TransportError:
                time.sleep(0.2)
        else:
            raise AssertionError("server did not start")
        print(f"  -- uvicorn latarnia.main:app, pid {self.proc.pid}, port {port}")
        return self

    def __exit__(self, *exc):
        self.http.close()
        self.proc.terminate()
        try:
            self.proc.wait(20)
        except Exception:
            self.proc.kill()
            self.proc.wait()

    def post(self, path, ip=None, **data):
        self.http.cookies.clear()
        # uvicorn trusts X-Forwarded-For from 127.0.0.1, which is how Caddy passes the client IP.
        return self.http.post(path, data=data, headers={"X-Forwarded-For": ip} if ip else {})

    def logs(self):
        return {"console": open("server.out").read(), "latarnia-main.log": open("logs/latarnia-main.log").read()}


def x01(e):
    with Server(e) as s:
        e.user("admin", su=True)
        carol = e.user("carol", active=False)
        tok, bogus = carol["setup"], "bogus-token-value-123"
        ok = eq([s.http.get(f"/auth/setup?token={tok}").status_code, s.http.get(f"/auth/setup?x=1&token={tok}").status_code,
                 s.http.get(f"/auth/setup?token={bogus}").status_code, s.http.get("/auth/setup").status_code,
                 s.http.get("/api/apps?status=pending").status_code,
                 s.post(f"/auth/setup?token={bogus}", B, code="482913").status_code,
                 s.post(f"/auth/setup?token={tok}", B, code=e.bad(carol)).status_code,
                 s.post(f"/auth/setup?token={tok}", B, code=e.good(carol)).status_code,
                 s.http.get(f"/auth/setup?token={tok}").status_code],
                [200, 200, 400, 303, 401, 400, 400, 303, 400], "GET/POST /auth/setup and /api/apps statuses")
        st = [s.post("/auth/login", A, username="carol", code=e.bad(carol)).status_code for _ in range(5)]
        ok &= eq(st, [401] * 5, "5 wrong codes from A")
        ok &= e.blocked(s.post("/auth/login", A, username="carol", code=e.good(carol)), "correct code from A")
        ok &= eq(s.post("/auth/login", B, username="carol", code=e.good(carol)).status_code, 303, "correct code from B")
        s.http.get("/auth/setup?%74oken=percent-key-probe")
    logs = s.logs()
    con = logs["console"]
    for name, text in logs.items():
        ok &= check(len(text) > 500 and tok not in text and bogus not in text,
                    f"{name} ({len(text)} chars): real and bogus setup tokens absent")
        ok &= eq(len(re.findall(r"auth_event=", text)), 10, f"{name}: audit lines")
    acc = [l for l in con.splitlines() if "/auth/setup?" in l and "%74" not in l]
    ok &= check(len(acc) == 7 and all("token=***" in l for l in acc), f"7 access lines for a setup link, all redacted (got {len(acc)})")
    ok &= check('"GET /api/apps?status=pending HTTP/1.1" 401' in con, "/api/apps?status=pending line unchanged")
    for l in acc[:2] + [l for l in logs["latarnia-main.log"].splitlines() if "auth_event" in l][-2:]:
        print(f"       | {l}")
    ok &= check(re.search(rf"auth_event=login result=blocked reason=ip user=carol ip={A} retry_after=\d+$", con, re.M), "blocked line in the console")
    ok &= check(f"auth_event=setup result=ok user=carol user_id={carol['id']} ip={B}" in con, "setup ok line in the console")
    ok &= check("Traceback" not in con, "no traceback in the server output")
    print(f"  info a percent-encoded parameter name (?%74oken=...) is {'NOT ' if 'percent-key-probe' in con else ''}redacted (not a criterion)")
    return ok


def x02(e):
    e.local()
    want = f"auth_event=login result=failed reason=unknown_user user=<invalid> ip={A}"
    names = ["admin\x00", "\x00", "a\x00b", "admin\x00", "x\x00"]
    ok = eq([e.login(A, n, "482913").status_code for n in names], [401] * 5, "5 usernames with a NUL byte")
    ok &= eq(e.audit(), [want] * 5, "audit lines")
    ok &= e.blocked_login(A, e.admin, "they counted toward the IP limit: correct code")
    ok &= e.ok_login(B, e.admin, "control, other IP: correct code")
    print("  -- same against the uvicorn process")
    with Server(e) as s:
        hdr = {"Content-Type": "application/x-www-form-urlencoded", "X-Forwarded-For": A}
        st = [s.http.post("/auth/login", content=f"username={u}&code=482913", headers=hdr).status_code
              for u in ("admin%00", "%00", "a%00b", "%ED%A0%80", "%FF%FE")]
        ok &= eq(st, [401] * 5, "3 NUL usernames, a lone surrogate and invalid UTF-8")
        ok &= e.blocked(s.post("/auth/login", A, username="admin", code=e.good(e.admin)), "correct code from A")
    con = s.logs()["console"]
    return ok & eq(con.count(want), 5, "audit lines in the console") & check("Traceback" not in con, "no traceback")


def t025diff(base):
    """Every test and helper that BASE has in tests/ still exists with the same assertions."""
    import ast
    import subprocess

    def git(*a):
        return subprocess.run(["git", *a], check=True, capture_output=True, text=True).stdout

    def funcs(src):
        return {n.name: n for n in ast.walk(ast.parse(src)) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    ok = True
    for line in git("diff", "--name-status", base, "--", "tests").splitlines():
        st, path, *_ = line.split("\t")
        if st == "A" or not path.endswith(".py"):
            continue
        if st != "M":
            ok &= check(False, f"{path}: status {st}")
            continue
        b, c = funcs(git("show", f"{base}:{path}")), funcs(open(path).read())
        changed = [n for n in b if n not in c or ast.dump(b[n]) != ast.dump(c[n])]
        tests = [n for n in changed if n.startswith("test_")]
        ok &= check(not tests, f"{path}: {len(b) - len(changed)}/{len(b)} {base} functions identical, {len(set(c) - set(b))} new; "
                               f"changed tests: {tests or 'none'}; changed helpers/fixtures: {changed or 'none'}")
    return ok


SCRIPT = os.path.abspath(__file__)


def main():
    arg = sys.argv[1] if len(sys.argv) > 1 else ""
    if arg == "serve":
        return serve(int(sys.argv[2]))
    if arg == "025diff":
        ok = t025diff(sys.argv[2] if len(sys.argv) > 2 else "dev")
        print(f"{'PASS' if ok else 'FAIL'} t31-025 (static: existing tests unchanged)")
        return 0 if ok else 1
    fn = globals().get(arg if arg.startswith("x") else f"t{arg}")
    if len(sys.argv) != 2 or not callable(fn):
        print(__doc__)
        return 2
    tmp, e = enter_tmp(), None
    try:
        e = Env()
        ok = fn(e if arg.startswith("x") else e.local())
    except (AssertionError, IndexError, KeyError) as exc:
        ok = check(False, f"{type(exc).__name__}: {exc}")
    finally:
        if e is not None:
            e.close()
        os.chdir("/")
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"{'PASS' if ok else 'FAIL'} t31-{arg} {'test_' + NAMES[int(arg)] if arg.isdigit() else ''}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
