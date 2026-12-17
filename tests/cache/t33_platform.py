"""T-0033 harness: the REAL Latarnia platform, run locally (ENV=dev) in a temp env root.

`latarnia.main:app` runs under uvicorn in a child process, with its full lifespan: real
routes, real ui_renderer, real App Registry and discovery, real SubprocessLauncher starting
real App processes, real MCP gateway, real Redis Streams consumer and /ws/activity, real
auth (dev TOTP bypass of T-0010, set in the temp secrets.env) on the real local Postgres.

Isolation (nothing of the primary checkout is read or written except the Postgres
connection settings of its config/config.json):
  - cwd = a temp env root with its own config/config.json, secrets.env, apps/, data/, logs/,
    caddy/ (the platform writes there only);
  - auth DB `latarnia_platform_t33_<tag>` (dropped before and after), Redis db 11 (must be
    empty at start; flushed after), App ports 8170-8189, MCP ports 9070-9089;
  - Caddy is never reloaded (admin URL and main Caddyfile pointed at nothing, as t31 does).

The only in-process change to the platform: the Manifest `version` must match
^\\d+\\.\\d+\\.\\d+$, so it cannot carry the payload through latarnia.json. The serve child
sets `version` on the real registry entry of `t33_payload` right after the real discovery
(the closest level to real data: same registry, same /api/apps serializer, same page).

Usage (library): `with Platform(src, "new") as p: ...`;  child: `t33_platform.py serve ...`.
"""
import base64
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CACHE = ROOT / "tests" / "cache"
FIX = CACHE / "fixtures"
PRIMARY = Path(subprocess.check_output(
    ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=ROOT, text=True).strip()).parent
REDIS_DB = 11
COOKIE = "latarnia_session"

EXACT_P = '"><img src=x onerror="window.__pwned=1">\'</script>'


def P(tag, slash=True):
    """The payload P of the task, with `window.__hit_<tag>=1` added to its handler so a
    firing can be attributed to the field that carried it. Same breaking characters as P;
    slash=False drops the trailing `</script>` (a value that must pass through a URL path
    segment, which the platform's router splits at `/`)."""
    return f'"><img src=x onerror="window.__pwned=1;window.__hit_{tag}=1">\'' + ("</script>" if slash else "")


def payload_data():
    items = [{"id": P("itemid"), P("key"): P("val"), "note": "row zero"},
             {"id": P("itemid2", False), "note": "row one"}]
    items += [{"id": i, "note": f"plain {i}"} for i in range(1, 24)]
    detail = {"id": P("itemid2", False), P("dkey"): P("dval"), "tags": ["plain", P("dlist")],
              "events": [{"id": 7, P("dnkey"): P("dnval")}]}
    return {
        "resources": ["items", P("res2", False), P("res")],
        "rows": {"items": items, P("res2", False): [{"id": 5, "name": P("res2val")}]},
        "details": {"items": {P("itemid2", False): detail, "1": dict(detail, id=1)}},
        "tools": [P("tool"), "t33_plain_tool"],
        "stream": P("stream"),
        "events": {"load": {"sender": P("sender_load"), "message": P("msg_load")},
                   "ws": {"sender": P("sender_ws"), "message": P("msg_ws")}},
        "log_lines": [P("applog"), "t33 payload app started"],
    }


def plain_data():
    items = [{"id": i, "name": f"item {i}", "done": i % 2 == 0, "created_at": f"2026-12-{(i % 28) + 1:02d}T10:00:00",
              "score": None if i % 5 == 0 else i * 1.5} for i in range(1, 26)]
    details = {str(i): {"id": i, "name": f"item {i}", "done": i % 2 == 0, "tags": ["alpha", "beta"],
                        "history": [{"id": 1, "step": "created"}, {"id": 2, "step": "checked"}]}
               for i in range(1, 26)}
    return {
        "resources": ["items", "events"],
        "rows": {"items": items, "events": [{"id": n, "kind": f"event {n}"} for n in range(1, 4)]},
        "details": {"items": details, "events": {str(n): {"id": n, "kind": f"event {n}"} for n in range(1, 4)}},
        "tools": ["t33_list", "t33_status"],
        "stream": "t33.plain.events",
        "events": {"load": {"sender": "t33_plain", "message": "t33 plain load event"},
                   "ws": {"sender": "t33_plain", "message": "t33 plain ws event"}},
        "log_lines": ["t33 line one", "t33 line two", "t33 line three"],
    }


def manifest(name, description, kind="service", **config):
    return {"name": name, "type": kind, "description": description, "version": "1.0.0",
            "author": "t33", "main_file": "app.py", "config": config}


APPS = {
    "t33_payload": (manifest("t33_payload", P("desc"), has_UI=True, redis_required=True, mcp_server=True,
                             redis_streams_publish=[P("stream")]), payload_data()),
    "t33_plain": (manifest("t33_plain", "t33 plain app", has_UI=True, redis_required=True, mcp_server=True,
                           redis_streams_publish=["t33.plain.events"]), plain_data()),
    "t33_bad": (manifest("t33_bad", "t33 app that is refused at start", requires_secrets=[P("err")]), None),
    # Started only when a check needs a fresh platform log line carrying P (the refusal is logged).
    "t33_bad2": (manifest("t33_bad2", "t33 app that writes P into the platform log", requires_secrets=[P("platlog")]), None),
    "t33_del": (manifest("t33_del", "t33 app to delete"), None),
    "t33_stream": (manifest("t33_stream", "t33 streamlit app", kind="streamlit"), None),
}


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def primary_pg():
    return json.loads((PRIMARY / "config" / "config.json").read_text()).get("postgres", {})


def pg_connect(dbname):
    import psycopg
    pg = primary_pg()
    return psycopg.connect(host=pg.get("host", "localhost"), port=pg.get("port", 5432), dbname=dbname,
                           user=pg.get("superuser") or None, password=pg.get("superuser_password") or None,
                           autocommit=True)


def drop_db(name):
    with pg_connect("postgres") as c:
        c.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s", (name,))
        c.execute(f'DROP DATABASE IF EXISTS "{name}"')


class Blocked(Exception):
    pass


class Platform:
    def __init__(self, src, tag, py=None):
        self.src = Path(src).resolve()
        self.tag = tag
        self.py = py or sys.executable
        self.db = f"latarnia_platform_t33_{tag}"
        self.proc = None

    # -- lifecycle -------------------------------------------------------------------
    def __enter__(self):
        import redis
        if os.environ.get("ENV", "dev") != "dev":
            raise Blocked(f"ENV={os.environ.get('ENV')} refused (dev only)")
        self.redis = redis.Redis(db=REDIS_DB)
        if self.redis.dbsize():
            raise Blocked(f"Redis db {REDIS_DB} is not empty: another user? not touching it")
        drop_db(self.db)
        self.tmp = Path(tempfile.mkdtemp(prefix=f"t33_{self.tag}_")).resolve()
        for d in ("config", "data", "logs", "apps"):
            (self.tmp / d).mkdir()
        cfg = {"postgres": primary_pg(), "redis": {"db": REDIS_DB},
               "process_manager": {"data_dir": str(self.tmp / "data"), "logs_dir": str(self.tmp / "logs"),
                                   "port_range": {"start": 8170, "end": 8189},
                                   "mcp_port_range": {"start": 9070, "end": 9089}},
               "mcp": {"enabled": True}, "logging": {"level": "INFO"}}
        cfg["postgres"].update(database_prefix=f"t33{self.tag}_", role_prefix=f"t33{self.tag}_")
        (self.tmp / "config" / "config.json").write_text(json.dumps(cfg))
        sec = self.tmp / "secrets.env"
        sec.write_text(f"LATARNIA_TOTP_ENC_KEY={base64.b64encode(secrets.token_bytes(32)).decode()}\n"
                       f"LATARNIA_JWT_SECRET={secrets.token_urlsafe(32)}\nLATARNIA_DEV_TOTP_BYPASS=1\n")
        sec.chmod(0o600)
        for name, (man, data) in APPS.items():
            d = self.tmp / "apps" / name
            d.mkdir()
            (d / "latarnia.json").write_text(json.dumps(man))
            (d / "requirements.txt").write_text("")
            src = FIX / ("t33_stream" if man["type"] == "streamlit" else "t33_app") / "app.py"
            shutil.copy(src, d / "app.py")
            (d / "t33_data.json").write_text(json.dumps(data or plain_data()))
        self.port = free_port()
        self.base = f"http://localhost:{self.port}"
        self.out = open(self.tmp / "server.out", "w+")
        env = dict(os.environ, ENV="dev", PYTHONPATH=str(self.src), PYTHONDONTWRITEBYTECODE="1")
        self.proc = subprocess.Popen(
            [self.py, str(CACHE / "t33_platform.py"), "serve", str(self.port), self.db, P("version")],
            cwd=self.tmp, env=env, stdout=self.out, stderr=subprocess.STDOUT)
        import httpx
        for _ in range(300):
            if self.proc.poll() is not None:
                raise RuntimeError("platform exited:\n" + (self.tmp / "server.out").read_text()[-3000:])
            try:
                if httpx.get(self.base + "/auth/login", timeout=2).status_code == 200:
                    break
            except httpx.TransportError:
                time.sleep(0.2)
        else:
            raise RuntimeError("platform did not start")
        first = (self.tmp / "server.out").read_text().splitlines()[0]
        assert first.startswith("t33 code under test: ") and first.split(": ", 1)[1].startswith(str(self.src)), first
        print(f"  -- real platform ({self.tag}) pid {self.proc.pid} on {self.base}; {first}")
        print(f"  -- env root {self.tmp}; auth DB {self.db}; Redis db {REDIS_DB}")
        self._seed()
        return self

    def __exit__(self, *exc):
        self.stop()

    def stop(self):
        import psutil
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(40)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        left = []
        for pr in psutil.process_iter(["pid", "cmdline", "cwd"]):
            try:
                text = " ".join(pr.info["cmdline"] or []) + " " + (pr.info["cwd"] or "")
            except Exception:
                continue
            if str(self.tmp) in text and pr.pid != os.getpid():
                left.append(pr)
        for pr in left:
            try:
                pr.kill()
            except Exception:
                pass
        if left:
            print(f"  -- killed {len(left)} leftover process(es) of the env root")
        self.redis.flushdb()
        drop_db(self.db)
        self.out.close()
        shutil.rmtree(self.tmp, ignore_errors=True)
        print(f"  -- real platform ({self.tag}) stopped; temp env root, auth DB and Redis db {REDIS_DB} removed")

    # -- data --------------------------------------------------------------------------
    def sql(self, query, args=()):
        with pg_connect(self.db) as c:
            cur = c.execute(query, args)
            return cur.fetchall() if cur.description else None

    def user(self, name, superuser=False):
        self.sql("INSERT INTO users (username, is_superuser, is_active) VALUES (%s, %s, TRUE)", (name, superuser))

    def login(self, name):
        import httpx
        r = httpx.post(self.base + "/auth/login", data={"username": name, "code": "123456"}, timeout=10)
        assert r.status_code == 303 and COOKIE in r.cookies, f"login {name}: {r.status_code}"
        return r.cookies[COOKIE]

    def client(self, session):
        import httpx
        return httpx.Client(base_url=self.base, cookies={COOKIE: session}, timeout=30)

    def apps(self, http):
        return {a["name"]: a for a in http.get("/api/apps").json()["apps"]}

    def app_port(self, name):
        return self.apps(self.admin)[name]["runtime_info"]["assigned_port"]

    def app_call(self, name, method, path):
        import httpx
        return httpx.request(method, f"http://127.0.0.1:{self.app_port(name)}{path}", timeout=10)

    def _seed(self):
        self.user("t33admin", superuser=True)
        self.admin = self.client(self.login("t33admin"))
        # t33user goes through the real invite + setup flow, so it holds a TOTP credential
        # (Activate refuses a user without one).
        import httpx
        r = self.admin.post("/api/auth/users", json={"username": "t33user"})
        assert r.status_code == 200, f"invite t33user: {r.status_code} {r.text[:200]}"
        path = "/auth/setup?" + r.json()["setup_url"].split("?", 1)[1]
        assert httpx.get(self.base + path, timeout=10).status_code == 200
        assert httpx.post(self.base + path, data={"code": "123456"}, timeout=10).status_code == 303
        apps = self.apps(self.admin)
        self.ids = {n: a["app_id"] for n, a in apps.items()}
        assert set(APPS) <= set(self.ids), f"discovered: {sorted(self.ids)}"
        for name in ("t33_payload", "t33_plain"):
            r = self.admin.post(f"/api/apps/{self.ids[name]}/process/start")
            assert r.status_code == 200, f"start {name}: {r.status_code} {r.text[:300]}"
        r = self.admin.post(f"/api/apps/{self.ids['t33_bad']}/process/start")
        assert r.status_code == 500, f"t33_bad must be refused: {r.status_code}"
        for name in ("t33_payload", "t33_plain"):  # tools synced, stream consumer group in place
            for _ in range(60):
                a = self.apps(self.admin)[name]
                if a["mcp_info"]["registered_tools"]:
                    break
                time.sleep(0.5)
        time.sleep(3)  # the stream consumer polls every 2 s and reads from `$`
        for name in ("t33_payload", "t33_plain"):
            assert self.app_call(name, "GET", "/_t33/emit?which=load").status_code == 200
        for _ in range(40):
            acts = self.admin.get("/api/activity/recent?limit=20").json()["data"]["activities"]
            if len(acts) >= 2:
                break
            time.sleep(0.5)
        print(f"  -- seeded: users t33admin (superuser), t33user; started t33_payload, t33_plain; "
              f"t33_bad refused; {len(acts)} activity events")


# -- child process ----------------------------------------------------------------------

def serve(port, db, version):
    import uvicorn
    import latarnia
    print(f"t33 code under test: {Path(latarnia.__file__).resolve().parent}", flush=True)
    import latarnia.main as main
    main.auth_db.db_name = db
    main.caddy_manager.admin_url = "http://127.0.0.1:1"  # never touch a running Caddy
    main.caddy_manager.main_caddyfile = "/nonexistent/Caddyfile"
    real = main.app_manager.discover_apps

    def discover_apps():
        n = real()
        for entry in main.app_manager.registry.get_all_apps():
            if entry.name == "t33_payload":
                entry.version = version  # see module docstring
        return n
    main.app_manager.discover_apps = discover_apps
    uvicorn.run(main.app, host="127.0.0.1", port=port, log_level="info")


if __name__ == "__main__" and sys.argv[1:2] == ["serve"]:
    serve(int(sys.argv[2]), sys.argv[3], sys.argv[4])
