"""T-0032 acceptance checks (docs/Tasks/T-0032.md), independent of the pytest suite.

Every `/api/*` route checks the caller's role. `latarnia.main.app` is served by uvicorn on a
free loopback port with the lifespan OFF, and the checks send real HTTP requests (008: a real
Chromium). The route groups are parsed from the task file, not copied from the code or tests.

Nothing real can be reached: every manager and launcher is a recording fake (same method names
and signatures as the real class), the App Registry is an in-memory one with two Apps, the
identity stores answer from dicts (patched on the instances the middleware holds), any auth DB
or PgClient call is refused, and an audit hook refuses process launches, kills, rmtree and
Redis/Postgres connections made by the server's threads. Any refused attempt fails the check.

Usage: ENV=dev PYTHONPATH=src python tests/cache/t32_check.py <001|...|008>
       python tests/cache/t32_check.py dump <file>   permitted callers' responses, as JSON
       python tests/cache/t32_check.py 009diff [BASE]  (static half of t32-009)
PYTHONPATH may point at another src/ (its templates/ is taken from next to it).
Exit 0 = PASS, 1 = FAIL, 2 = refused/usage, 3 = NOT RUN (008: no browser).
"""
import os
import sys

if os.environ.get("ENV", "dev") != "dev":
    print(f"ENV={os.environ['ENV']} refused (dev only)", file=sys.stderr)
    sys.exit(2)
os.environ["ENV"] = "dev"

import ast
import inspect
import itertools
import json
import re
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[2]
TASK = ROOT / "docs/Tasks/T-0032.md"
ID = {"app_a": "a-id-71", "app_b": "b-id-82"}  # app_id != name, so mixing them up shows
STALE = "gone-id-93"                            # listed by managers, not in the App Registry
LOG_LINE = "t32 private log line"
KINDS = ("session", "token")


def check(ok, msg):
    print(f"  {'ok  ' if ok else 'FAIL'} {msg}")
    return bool(ok)


# -- route groups, from the task file ---------------------------------------------------------

def routes_in(text):
    """Every `METHOD /path` in `text`, with {a,b} alternatives expanded ({app_id} kept)."""
    found = []
    for method, path in re.findall(r"`(GET|POST|PUT|DELETE) (/api/[^`]+)`", text):
        parts = [p[1:-1].split(",") if p.startswith("{") and "," in p else [p]
                 for p in re.split(r"(\{[^}]*\})", path)]
        found += [(method, "".join(c)) for c in itertools.product(*parts)]
    return found


def groups():
    text = re.sub(r" *\n +(?=[^ -])", " ", TASK.read_text())  # unwrap list items
    line = {k: next(l for l in text.splitlines() if l.lstrip().startswith(f"- **{k}"))
            for k in ("Superuser:", "Role `full` on the App:", "Any role other than `none` on the App")}
    sup, full, any_role = (routes_in(l.replace("(status only, same as `GET /api/apps/{app_id}`)", ""))
                           for l in line.values())
    lst = next(l for l in text.splitlines() if "every listing:" in l).split("every listing:")[1]
    listings = re.findall(r"`(?:GET )?(/api/[^`]+)`", lst)
    sizes = (len(sup), len(full), len(any_role), len(listings))
    assert sizes == (24, 11, 3, 7), f"task file parsed to {sizes} routes, expected (24, 11, 3, 7)"
    return sup, full, any_role, listings


STATS = ("GET", "/api/apps/statistics")       # shadowed by GET /api/apps/{app_id}: 404
PORT_STATS = ("GET", "/api/ports/statistics")  # handler calls a PortManager method that does not exist

# The call that proves the handler ran: (fake, method); "*" = any fake (launcher differs per OS).
PROOF = {
    "GET /api/system/metrics": ("system_monitor", "get_system_summary"),
    "GET /api/system/redis": ("redis_monitor", "get_redis_metrics"),
    "GET /api/system/postgres": ("pg_client", "get_postgres_metrics"),
    "POST /api/apps/discover": ("app_manager", "discover_apps"),
    "POST /api/apps/{app_id}/prepare": ("app_manager", "prepare_app"),
    "DELETE /api/apps/{app_id}": ("app_manager", "unregister_app"),
    "GET /api/ports": ("port_manager", "get_allocated_ports"),
    "GET /api/ports/available": ("port_manager", "get_available_ports"),
    "POST /api/ports/cleanup": ("port_manager", "cleanup_stale_allocations"),
    "POST /api/services/{app_id}/create": ("service_manager", "create_service_file"),
    "POST /api/services/{app_id}/enable": ("service_manager", "enable_service"),
    "POST /api/services/{app_id}/disable": ("service_manager", "disable_service"),
    "DELETE /api/services/{app_id}": ("service_manager", "remove_service"),
    "GET /api/services/statistics": ("service_manager", "get_service_statistics"),
    "POST /api/health/start": ("health_monitor", "start_monitoring"),
    "POST /api/health/stop": ("health_monitor", "stop_monitoring"),
    "GET /api/health/status": ("health_monitor", "is_monitoring"),
    "GET /api/health/statistics": ("health_monitor", "get_health_statistics"),
    "PUT /api/health/config": ("health_monitor", "update_config"),
    "GET /api/secrets": ("secret_manager", "list_secrets"),
    "GET /api/mcp/status": ("mcp_gateway", "get_status"),
    "POST /api/services/{app_id}/start": ("service_manager", "start_service"),
    "POST /api/services/{app_id}/stop": ("service_manager", "stop_service"),
    "POST /api/services/{app_id}/restart": ("service_manager", "restart_service"),
    "GET /api/services/{app_id}/logs": ("service_manager", "get_service_logs"),
    "POST /api/apps/{app_id}/process/start": ("*", "start_service"),
    "POST /api/apps/{app_id}/process/stop": ("*", "stop_service"),
    "POST /api/apps/{app_id}/process/restart": ("*", "restart_service"),
    "POST /api/apps/{app_id}/streamlit/launch": ("streamlit_manager", "launch_streamlit_app"),
    "POST /api/apps/{app_id}/streamlit/stop": ("streamlit_manager", "stop_streamlit_app"),
    "POST /api/apps/{app_id}/streamlit/touch": ("streamlit_manager", "touch_app"),
    "GET /api/services/{app_id}/status": ("service_manager", "get_service_status"),
    "GET /api/health/{app_id}": ("health_monitor", "get_health_status"),
    "GET /api/apps/{app_id}/process/info": ("subprocess_launcher", "get_process_info"),
}


# -- the platform under test ------------------------------------------------------------------

class Fake:
    """Records every call; same method names, signatures and async-ness as the real class."""

    def __init__(self, name, cls, calls, answers=None):
        self.__dict__.update(_name=name, _cls=cls, _calls=calls, _answers=answers or {})

    def __getattr__(self, attr):
        real = getattr(self._cls, attr)  # AttributeError when the real class has no such method

        def call(*a, **kw):
            inspect.signature(real).bind(self, *a, **kw)
            self._calls.append((self._name, attr, [*map(str, a), *map(str, kw.values())]))
            value = self._answers.get(attr, True)
            if not inspect.iscoroutinefunction(real):
                return value

            async def coro():
                return value
            return coro()
        return call


class World:
    def __init__(self):
        import redis
        import latarnia.main as m
        from latarnia.caddy import CaddyConfigManager
        from latarnia.core.pg_client import PgClient
        from latarnia.core.redis_client import RedisHealthMonitor
        from latarnia.managers import AppManager, PortManager, ServiceManager
        from latarnia.managers.app_manager import (
            AppManifest, AppRegistry, AppRegistryEntry, AppRuntimeInfo, AppStatus, AppType)
        from latarnia.managers.health_monitor import HealthMonitor
        from latarnia.managers.mcp_gateway import MCPGateway
        from latarnia.managers.secret_manager import SecretManager
        from latarnia.managers.streamlit_manager import StreamlitManager
        from latarnia.managers.subprocess_launcher import SubprocessLauncher
        from latarnia.utils.system_monitor import SystemMonitor

        print(f"  code under test: {Path(m.__file__).parent}")
        self.m, self.AppType = m, AppType
        self.calls, self.refused, self.callers = [], [], {}
        self.tmp = tempfile.TemporaryDirectory(prefix="t32-")
        logs = Path(self.tmp.name)
        ids = [*ID.values(), STALE]

        def status(**kw):
            return NS(to_dict=lambda: {"state": "fake", **kw})
        fakes = {
            "service_manager": (ServiceManager, {
                "get_service_logs": [LOG_LINE], "get_service_status": status(),
                "get_all_service_statuses": {i: status() for i in ids}, "get_service_statistics": {}}),
            "health_monitor": (HealthMonitor, {
                "get_overall_status": {"overall_status": "green", "detail": None},
                "get_health_status": status(), "get_health_statistics": {},
                "get_all_health_statuses": {i: status() for i in ids}}),
            "port_manager": (PortManager, {"get_allocated_ports": [], "get_available_ports": [8101],
                                           "cleanup_stale_allocations": 0}),
            "streamlit_manager": (StreamlitManager, {
                "launch_streamlit_app": {"url": "about:blank", "port": 1, "pid": 1, "status": "running"},
                "get_running_apps": {i: {"port": 1} for i in ids}}),
            "subprocess_launcher": (SubprocessLauncher, {"get_process_info": {"uptime": "1m"}}),
            "secret_manager": (SecretManager, {"list_secrets": [], "load": {}}),
            "mcp_gateway": (MCPGateway, {
                "get_status": {"enabled": True},
                "get_tool_index": {f"{n}.tool": {"app_id": i, "app_name": n}
                                   for n, i in [*ID.items(), ("gone", STALE)]}}),
            "caddy_manager": (CaddyConfigManager, {}),
            "system_monitor": (SystemMonitor, {"get_system_summary": {}, "get_hardware_metrics": {}}),
            "redis_monitor": (RedisHealthMonitor, {"get_redis_metrics": {"status": "connected"}}),
            "pg_client": (PgClient, {"get_postgres_metrics": {"status": "connected"}}),
        }
        real_pg = m.pg_client
        for name, (cls, answers) in fakes.items():
            fake = Fake(name, cls, self.calls, answers)
            if name == "secret_manager":
                fake.__dict__["env"] = "dev"
            setattr(m, name, fake)
        m.db_provisioner = m.stream_manager = None
        m.service_manager.__dict__["linger_enabled"] = lambda *_: True

        # One AppManager object is shared with the routers' closures: keep it, gut it.
        am = m.app_manager
        app_fake = Fake("app_manager", AppManager, self.calls, {
            "discover_apps": 0, "get_orphaned_apps": [], "get_app_statistics": {}})
        for name, _ in inspect.getmembers(AppManager, inspect.isfunction):
            if not name.startswith("_"):
                setattr(am, name, getattr(app_fake, name))
        for name in ("port_manager", "db_provisioner", "stream_manager", "mcp_gateway", "caddy_manager"):
            setattr(am, name, None)
        self.registry = am.registry = AppRegistry(m.config_manager)
        for name, app_id in ID.items():
            man = AppManifest(name=name, type=AppType.SERVICE, description=name, version="1.0.0",
                              author="T32", main_file="app.py")
            self.registry.register_app(AppRegistryEntry(
                app_id=app_id, name=name, type=AppType.SERVICE, description=name, version="1.0.0",
                status=AppStatus.RUNNING, path=Path("/nonexistent/t32") / name, manifest=man,
                runtime_info=AppRuntimeInfo(assigned_port=1)))
            (logs / f"{app_id}.log").write_text(LOG_LINE + "\n")

        def logs_dir():
            self.calls.append(("config_manager", "get_logs_dir", []))
            return logs
        m.config_manager.get_logs_dir = logs_dir

        # Identities: patched on the instances the middleware and the routers hold.
        def session(tok):
            return tok if tok in self.callers and self.callers[tok]["kind"] == "session" else None

        def authorize(raw):
            c = self.callers.get(raw)
            return None if not c or c["kind"] != "token" else {
                "sub": raw, "super": c["super"], "apps": dict(c["roles"])}
        m.session_store.validate_session = session
        m.token_store.authorize = authorize
        m.user_store.get_user_by_id = lambda uid: {
            "id": uid, "username": uid, "is_active": True, "is_superuser": self.callers[uid]["super"]}
        m.role_store.get_role = lambda uid, app: self.callers[uid]["roles"].get(app, "none")
        m.role_store.get_all_roles = lambda uid: dict(self.callers[uid]["roles"])

        # Anything else that could leave the process is refused.
        def refuse(what):
            def call(*a, **kw):
                self.refused.append(what)
                raise RuntimeError(f"t32: refused {what}")
            return call
        for name in ("initialize", "query", "query_one", "execute", "execute_returning"):
            setattr(m.auth_db, name, refuse(f"auth_db.{name}"))
        for name, _ in inspect.getmembers(PgClient, inspect.isfunction):
            if not name.startswith("_"):
                setattr(real_pg, name, refuse(f"PgClient.{name}"))
        redis.from_url = lambda *a, **kw: NS(llen=lambda k: 0)
        main_thread = threading.get_ident()

        def audit(event, args):
            if threading.get_ident() == main_thread:  # this script (Playwright's driver)
                return
            bad = event in ("subprocess.Popen", "os.system", "os.kill", "os.killpg", "os.exec",
                            "os.posix_spawn", "shutil.rmtree")
            if event == "socket.connect":
                addr = args[1]
                bad = not isinstance(addr, tuple) or addr[1] in (5432, 6379, 2019)
            if bad:
                self.refused.append(event)
                raise RuntimeError(f"t32: refused {event}")
        sys.addaudithook(audit)

        import uvicorn
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        self.server = uvicorn.Server(uvicorn.Config(
            m.app, lifespan="off", log_config=None, timeout_graceful_shutdown=1))
        self.thread = threading.Thread(target=self.server.run, kwargs={"sockets": [sock]}, daemon=True)
        self.thread.start()
        end = time.time() + 15
        while not self.server.started:
            assert time.time() < end, "server did not start"
            time.sleep(0.05)
        import httpx
        self.http = httpx.Client(base_url=self.base, timeout=15)
        self.cookie = m.config_manager.config.auth.cookie_name

    def close(self):
        self.http.close()
        self.server.should_exit = True
        self.thread.join(5)
        self.tmp.cleanup()

    def caller(self, kind, roles=None, sup=False):
        """A new caller's request headers."""
        cred = f"t32-{kind}-{len(self.callers)}"
        self.callers[cred] = {"kind": kind, "roles": roles or {}, "super": sup}
        return {"Cookie": f"{self.cookie}={cred}"} if kind == "session" else \
               {"Authorization": f"Bearer {cred}"}

    def send(self, route, headers, app_id=ID["app_a"]):
        """One real request; returns (status, text, calls it made on the fakes)."""
        method, path = route
        kind = self.AppType.STREAMLIT if "/streamlit/" in path else self.AppType.SERVICE
        for name in ID:
            self.registry.get_app(ID[name]).type = kind
        del self.calls[:]
        body = {"json": {"timeout_seconds": 5}} if method == "PUT" else {}
        r = self.http.request(method, path.replace("{app_id}", app_id), headers=headers, **body)
        return r.status_code, r.text, list(self.calls)

    # -- assertions over a group

    def denied(self, label, routes, headers, app="app_a", want=403):
        """Every route answers `want` (the shadowed one: 404) and touches no fake at all."""
        bad = []
        for r in routes:
            code, _, calls = self.send(r, headers, ID.get(app, app))
            exp = 404 if r == STATS and want == 403 else want
            if code != exp or calls:
                bad.append(f"{r[0]} {r[1]} -> {code}, calls {[c[:2] for c in calls]}")
        return self.group(label, routes, bad, f"all {want}, no manager called")

    def reached(self, label, routes, headers, app="app_a"):
        bad = [f"{r[0]} {r[1]}: {why}" for r in routes if (why := self.miss(r, headers, ID[app]))]
        return self.group(label, routes, bad, "all reach their handler")

    def miss(self, r, headers, app_id):
        """Why the request did not get through to the handler, or None."""
        code, text, calls = self.send(r, headers, app_id)
        if code in (401, 403):
            return f"{code}"
        key = " ".join(r)
        if r == STATS:
            return None if code == 404 else f"{code}, expected the shadowing route's 404"
        if r == PORT_STATS:
            return None if code == 500 and "get_statistics" in text else f"{code} {text[:80]}"
        if code != 200:
            return f"{code} {text[:120]}"
        if key == "GET /api/config":
            return None if "process_manager" in text else text[:80]
        if key == "GET /api/apps/{app_id}/logs":
            return None if LOG_LINE in text else text[:80]
        fake, method = PROOF[key]
        hits = [c for c in calls if c[1] == method and fake in ("*", c[0])]
        if not hits or ("{app_id}" in key and not any(app_id in c[2] for c in hits)):
            return f"{code} but {method}({app_id}) not called: {calls}"
        return None

    @staticmethod
    def group(label, routes, bad, what):
        ok = check(not bad, f"{label}: {len(routes)} routes, {what}" + (f" -- {len(bad)} WRONG" if bad else ""))
        for b in bad:
            print(f"         {b}")
        return ok


# -- criteria ---------------------------------------------------------------------------------

def t001(w):
    """(a) the delivered completeness check on routes added here; (b) over HTTP, what every
    /api route outside the three groups answers to a caller with no role."""
    import importlib.util

    from fastapi import APIRouter, FastAPI
    from starlette.responses import JSONResponse
    from starlette.routing import Route
    spec = importlib.util.spec_from_file_location("t32_suite", ROOT / "tests/unit/test_api_route_access.py")
    suite = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(suite)
    app = w.m.app
    base = list(app.router.routes)

    def report():
        to_fix, stale = suite._completeness(app, suite.UNGUARDED_ALLOWED)
        return to_fix, stale

    def passes():
        try:
            suite.test_every_api_route_is_guarded_or_listed()
            return True
        except AssertionError:
            return False
    ok = check(passes() and report() == ([], []), "current routes: the completeness test passes")

    async def h():
        return {}

    async def plain(request):
        return JSONResponse({})

    def first(add):
        def f():
            add()
            app.router.routes.insert(0, app.router.routes.pop())
        return f

    def routed():
        r = APIRouter(prefix="/api/zz-inc")
        r.add_api_route("/x", h)
        app.include_router(r)
    cases = {
        "unguarded GET /api/zz-unguarded": (lambda: app.add_api_route("/api/zz-unguarded", h), "/api/zz-unguarded"),
        "include_router": (routed, "/api/zz-inc/x"),
        "mounted sub-app": (lambda: app.mount("/api/zz-mnt", FastAPI()), "/api/zz-mnt"),
        "sub-app mounted at /api": (lambda: app.mount("/api", FastAPI()), "/api"),
        "WebSocket": (lambda: app.add_api_websocket_route("/api/zz-sock", h), "/api/zz-sock"),
        "HEAD-only": (lambda: app.add_api_route("/api/zz-h", h, methods=["HEAD"]), "HEAD /api/zz-h"),
        "plain Starlette Route": (lambda: app.router.routes.append(Route("/api/zz-st", plain)), "/api/zz-st"),
        "catch-all /{x:path}": (lambda: app.add_api_route("/{x:path}", h), "/{x:path}"),
        "catch-all /{a}/{b}": (lambda: app.add_api_route("/{a}/{b}", h), "/{a}/{b}"),
        "duplicate of guarded DELETE, declared first": (
            first(lambda: app.add_api_route("/api/apps/{app_id}", h, methods=["DELETE"])),
            "DELETE /api/apps/{app_id}"),
        "duplicate of guarded GET, declared last": (lambda: app.add_api_route("/api/secrets", h), "GET /api/secrets"),
        "duplicate of listed GET": (first(lambda: app.add_api_route("/api/services", h)), "GET /api/services"),
        "open method on a guarded path": (
            lambda: app.add_api_route("/api/secrets", h, methods=["POST"]), "POST /api/secrets"),
    }
    for name, (add, want) in cases.items():
        try:
            add()
            to_fix, stale = report()
            failed = not passes()
        finally:
            app.router.routes[:] = base
        ok &= check(failed and len(to_fix) == 1 and want in to_fix[0] and not stale,
                    f"{name}: the test fails and reports exactly it (reported {to_fix})")
    # A guard removed from an existing route is reported too.
    victim = next(r for r in base if r.path == "/api/config")
    kept = victim.dependant.dependencies
    victim.dependant.dependencies = []
    try:
        ok &= check(report()[0] == ["GET /api/config"], f"guard taken off GET /api/config: {report()[0]}")
    finally:
        victim.dependant.dependencies = kept
    ok &= check(passes(), "routes restored: passes again")

    # (b) own walk over the served routes.
    sup, full, any_role, listings = groups()
    guarded = {*sup, *full, *any_role}
    served = {(meth, r.path) for r in base if getattr(r, "path", "").startswith("/api")
              for meth in (r.methods - {"HEAD"})}
    ok &= check(guarded <= served, f"all {len(guarded)} routes named in the task exist ({len(served)} served)")
    own = {("GET", "/api/auth/roles"), ("GET", "/api/auth/tokens"), ("POST", "/api/auth/tokens"),
           ("DELETE", "/api/auth/tokens/{token_id}"), ("GET", "/api/activity/recent")}
    rest = sorted(served - guarded - own - {("GET", p) for p in listings})
    for kind in KINDS:
        hdr = w.caller(kind)
        bad = []
        for meth, path in rest:
            url = path.replace("{app_name}", "app_a").replace("{kind}", "rest")
            url = re.sub(r"\{(?!app_id)[^}]+\}", "x", url)
            code, _, calls = w.send((meth, url), hdr)
            # Docs routes resolve a browser session only: a token gets 401 there.
            if code not in ((401, 403) if "/api/docs/" in path or "/api/auth/" in path else (403,)) or calls:
                bad.append(f"{meth} {path} -> {code} {calls}")
        ok &= w.group(f"{kind}, no role, routes that check access themselves", rest, bad, "all denied")
    return ok


def t002(w):
    sup, full, any_role, _ = groups()
    ok = True
    for kind in KINDS:
        for label, roles in (("role none (explicit)", {"app_a": "none", "app_b": "none"}), ("no roles", {})):
            h = w.caller(kind, roles)
            ok &= w.denied(f"{kind}, {label}, Superuser", sup, h)
            ok &= w.denied(f"{kind}, {label}, `full`", full, h)
            ok &= w.denied(f"{kind}, {label}, any role", any_role, h)
    return ok


def t003(w):
    _, full, any_role, _ = groups()
    ok = True
    for kind in KINDS:
        for role in ("webUI-full", "webUI-med", "webUI-low"):
            h = w.caller(kind, {"app_a": role})
            ok &= w.denied(f"{kind}, {role} on app_a, `full` on app_a", full, h)
            ok &= w.reached(f"{kind}, {role} on app_a, any role on app_a", any_role, h)
            ok &= w.denied(f"{kind}, {role} on app_a, any role on app_b", any_role, h, "app_b")
            ok &= w.denied(f"{kind}, {role} on app_a, `full` on app_b", full, h, "app_b")
    return ok


def t004(w):
    sup, full, any_role, _ = groups()
    ok = True
    for kind in KINDS:
        h = w.caller(kind, {"app_a": "full"})
        ok &= w.reached(f"{kind}, full on app_a, `full` on app_a", full, h)
        ok &= w.reached(f"{kind}, full on app_a, any role on app_a", any_role, h)
        ok &= w.denied(f"{kind}, full on app_a, `full` on app_b", full, h, "app_b")
        ok &= w.denied(f"{kind}, full on app_a, any role on app_b", any_role, h, "app_b")
        ok &= w.denied(f"{kind}, full on app_a, Superuser (app_a)", sup, h)
        code, _, calls = w.send(("DELETE", "/api/apps/{app_id}?delete_folder=true"), h)
        ok &= check(code == 403 and not calls and w.registry.get_app(ID["app_a"]) is not None,
                    f"{kind}: DELETE app_a?delete_folder=true -> 403, nothing called (got {code} {calls})")
    return ok


def t005(w):
    sup, full, any_role, _ = groups()
    ok = True
    for kind in KINDS:
        h = w.caller(kind, sup=True)
        ok &= w.reached(f"{kind}, superuser, every guarded route on app_a", sup + full + any_role, h)
        ok &= w.reached(f"{kind}, superuser, per-App routes on app_b", full + any_role, h, "app_b")
    return ok


def listed(w, path, headers):
    """(app ids returned, count field or None) of one listing."""
    url = path.replace("{app_type}", "service").replace("{status}", "running")
    code, text, _ = w.send(("GET", url), headers)
    assert code == 200, f"GET {url} -> {code} {text[:100]}"
    d = json.loads(text)
    if "apps" in d:
        return sorted(a["app_id"] for a in d["apps"]), d.get("total_count", d.get("count"))
    if path == "/api/mcp/tools":
        return sorted(t["app_id"] for t in d["data"]["tools"].values()), d["data"]["count"]
    return sorted(d["data"] if "data" in d else d), None


def t006(w):
    *_, listings = groups()
    a, b = ID["app_a"], ID["app_b"]
    managers = ("/api/services", "/api/health", "/api/streamlit/running", "/api/mcp/tools")
    ok = True
    for kind in KINDS:
        for label, h, want in (
                ("role on app_a only", w.caller(kind, {"app_a": "webUI-low"}), [a]),
                ("role none everywhere", w.caller(kind, {"app_a": "none", "app_b": "none"}), []),
                ("superuser", w.caller(kind, sup=True), [a, b]),
                ("full on both + on the unregistered App",
                 w.caller(kind, {"app_a": "full", "app_b": "full", "gone": "full", STALE: "full"}), [a, b])):
            for path in listings:
                exp = want + [STALE] if label == "superuser" and path in managers else want
                got, count = listed(w, path, h)
                ok &= check(got == exp and count in (None, len(exp)),
                            f"{kind}, {label}: {path} == {exp} (got {got}, count {count})")
    return ok


def t007(w):
    sup, full, any_role, listings = groups()
    ok = True
    for kind in KINDS:
        for label, h in (("no role", w.caller(kind)), ("full on app_a", w.caller(kind, {"app_a": "full"})),
                         ("superuser", w.caller(kind, sup=True))):
            ok &= w.denied(f"{kind}, {label}, unknown app_id", full + any_role, h, "no-such-app", want=404)
    every = sup + full + any_role + [("GET", p) for p in listings]
    for label, h in (("no credentials", {}), ("unknown session cookie", {"Cookie": f"{w.cookie}=bogus"}),
                     ("invalid token", {"Authorization": "Bearer bogus"})):
        ok &= w.denied(label, every, h, want=401)
    return ok


MANAGED = ("View Logs", "Start", "Stop", "Restart", "Launch", "Delete App")


def t008(w):
    from playwright.sync_api import Error, sync_playwright
    w.registry.get_app(ID["app_a"]).type = w.AppType.SERVICE
    w.registry.get_app(ID["app_b"]).type = w.AppType.STREAMLIT
    service, streamlit = {"View Logs", "Start", "Stop", "Restart"}, {"View Logs", "Launch"}
    both = {"app_a": "webUI-low", "app_b": "webUI-low"}
    # caller -> {(App, place): the managed buttons that must be there}
    none = {(n, p): set() for n in ID for p in ("tile", "modal")}
    full = {("app_a", "tile"): {"View Logs"}, ("app_a", "modal"): service,
            ("app_b", "tile"): streamlit, ("app_b", "modal"): streamlit}
    sup = {k: v | ({"Delete App"} if k[1] == "modal" else set()) for k, v in full.items()}
    mixed = {**none, **{k: v for k, v in full.items() if k[0] == "app_b"}}
    callers = (("webUI-low", w.caller("session", both), none),
               ("full", w.caller("session", {n: "full" for n in ID}), full),
               ("superuser", w.caller("session", sup=True), sup),
               ("low on app_a, full on app_b", w.caller("session", {**both, "app_b": "full"}), mixed))
    ok = True
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Error as exc:
            print(f"  NOT RUN: no browser: {str(exc).splitlines()[0]}")
            return None
        for label, hdr, want in callers:
            ctx = browser.new_context()
            ctx.add_cookies([{"name": w.cookie, "value": hdr["Cookie"].split("=", 1)[1], "url": w.base}])
            page = ctx.new_page()
            errors, dialogs = [], []
            page.on("pageerror", lambda e: errors.append(str(e)))

            def on_dialog(d):
                dialogs.append(d.message)
                d.accept()
            page.on("dialog", on_dialog)

            def tile(app):
                return page.locator(".card.h-100.hh-card", has=page.locator(".card-title span", has_text=app))

            def open_page():
                page.goto(f"{w.base}/dashboard")
                tile("app_a").wait_for()
                tile("app_b").wait_for()
                assert page.evaluate("typeof bootstrap") == "object", "Bootstrap (CDN) did not load"

            def modal(app):
                tile(app).get_by_role("button", name="Details").click()
                m = page.locator("#appDetailsContent")
                m.locator("h4", has_text=app).wait_for()
                return m

            def buttons(box):
                seen = {re.sub(r"[^\w ]", "", t).strip() for t in box.locator("button, a").all_inner_texts()}
                return {"Launch" if t.startswith("Launch") else t for t in seen} & set(MANAGED)

            open_page()
            for app in ID:
                got = buttons(tile(app))
                ok &= check(got == want[app, "tile"], f"{label}: {app} tile shows {sorted(want[app, 'tile'])} (got {sorted(got)})")
                box = modal(app)
                got = buttons(box)
                hooks = box.locator("[onclick]").evaluate_all("els => els.map(e => e.getAttribute('onclick'))")
                ok &= check(got == want[app, "modal"],
                            f"{label}: {app} modal shows {sorted(want[app, 'modal'])} (got {sorted(got)})")
                if label == "webUI-low":
                    ok &= check(not hooks, f"{label}: {app} modal has no action handler at all (got {hooks})")
                open_page()

            def click(app, name, proof, expect_dialog):
                """The button works end to end: its request reaches the fake with the App's id."""
                nonlocal ok
                open_page()
                del w.calls[:], dialogs[:]
                modal(app).get_by_role("button", name=name).click()
                end = time.time() + 10
                while time.time() < end and not any(c[1] == proof for c in w.calls):
                    page.wait_for_timeout(50)
                page.wait_for_timeout(300)
                hit = [c for c in w.calls if c[1] == proof]
                told = any(expect_dialog in d for d in dialogs) if expect_dialog else True
                ok &= check(hit and told and (proof == "get_logs_dir" or ID[app] in hit[0][2]),
                            f"{label}: click {name!r} on {app} reaches {proof} (dialogs {[d[:30] for d in dialogs]})")
            if label in ("full", "superuser"):
                for name, proof in (("Start", "start_service"), ("Stop", "stop_service"), ("Restart", "restart_service")):
                    click("app_a", re.compile(f"^{name}$"), proof, "successfully")
                logs = ("app_a", "View Logs", "get_logs_dir", None)
                if sys.platform.startswith("linux"):
                    logs = ("app_a", "View Logs", "get_service_logs", None)
                click(*logs)
                ok &= check(LOG_LINE in page.locator("#logContent").inner_text(), f"{label}: the log text is shown")
                click("app_b", re.compile("Launch"), "launch_streamlit_app", None)
            if label == "superuser":
                click("app_a", "Delete App", "unregister_app", "Delete")
            ok &= check(not errors, f"{label}: no uncaught page error (got {errors[:3]})")
            ctx.close()
        browser.close()
    return ok


def dump(w, out):
    """Status + body of every guarded route and listing for permitted callers (to diff two src/)."""
    sup, full, any_role, listings = groups()
    res = {}
    for kind in KINDS:
        for label, h, routes in (
                ("superuser", w.caller(kind, sup=True), sup + full + any_role),
                ("full", w.caller(kind, {"app_a": "full"}), full + any_role)):
            for r in routes:
                code, text, calls = w.send(r, h)
                res[f"{kind} {label} {' '.join(r)}"] = [code, text, calls]
        h = w.caller(kind, sup=True)
        for p in listings:
            code, text, _ = w.send(("GET", p.replace("{app_type}", "service").replace("{status}", "running")), h)
            res[f"{kind} superuser listing {p}"] = [code, re.sub(r'"(discovered_at|last_updated)":"[^"]*"', "", text)]
    text = re.sub(re.escape(w.tmp.name), "TMP", json.dumps(res, indent=1, sort_keys=True))
    Path(out).write_text(re.sub(r'\\"(discovered_at|last_updated)\\":\\"[^"]*\\"', "", text))
    print(f"  {len(res)} responses -> {out}")
    return True


def t009diff(base):
    """Existing test files: the only edits since BASE pass a request to the two listing handlers
    whose signature changed; nothing removed, no assertion changed."""
    def git(*a):
        return subprocess.run(["git", "-C", str(ROOT), *a], check=True, capture_output=True, text=True).stdout

    class DropRequest(ast.NodeTransformer):
        def visit_Call(self, n):
            self.generic_visit(n)
            if ast.unparse(n.func) in ("main.get_apps_by_type", "main.get_apps_by_status") and len(n.args) == 2 \
                    and ast.unparse(n.args[1]) in ("req()", "_request()"):
                n.args = n.args[:1]
            return n
    ok = True
    for line in git("diff", "--name-status", base, "--", "tests").splitlines():
        st, path = line.split("\t")[:2]
        if st == "A" or path.startswith("tests/cache/t32_"):
            continue
        same = st == "M" and path.endswith(".py") and \
            ast.dump(DropRequest().visit(ast.parse(git("show", f"{base}:{path}")))) == \
            ast.dump(DropRequest().visit(ast.parse((ROOT / path).read_text())))
        ok &= check(same, f"{path} ({st}): identical to {base} but for the added request argument")
    return ok


def main():
    arg = sys.argv[1] if len(sys.argv) > 1 else ""
    if arg == "009diff":
        ok = t009diff(sys.argv[2] if len(sys.argv) > 2 else "dev")
        print(f"{'PASS' if ok else 'FAIL'} t32-009 (static: existing tests unchanged)")
        return 0 if ok else 1
    run = {"dump": lambda w: dump(w, sys.argv[2])}.get(arg) or globals().get(f"t{arg}")
    if not run or not (arg == "dump" or arg.isdigit()):
        print(__doc__)
        return 2
    w = World()
    try:
        ok = run(w)
    except AssertionError as exc:
        ok = check(False, f"{exc}")
    finally:
        w.close()
    if ok is None:
        print(f"NOT RUN t32-{arg}")
        return 3
    ok &= check(not w.refused, f"nothing tried to leave the fakes (refused: {sorted(set(w.refused))})")
    print(f"{'PASS' if ok else 'FAIL'} t32-{arg}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
