"""T-0030 acceptance checks (docs/Tasks/T-0030.md), independent of the pytest suite.

On every use a Machine Token grants at most its owner's CURRENT role. Nothing is mocked:
this runs the platform app itself (`latarnia.main.app`: real JWTAuthMiddleware, auth router,
GET /api/apps/{app_id}, UserStore/RoleStore/MachineTokenStore and MCPGateway as main.py wires
them) on real local dev Postgres. The only redirections are the auth DB name (scratch DB,
dropped on exit), LATARNIA_JWT_SECRET, mcp.enabled, two Apps put in the in-memory registry, and a trivial
GET /api/ping route. Tokens and roles are created through the real HTTP endpoints. The app's
lifespan is NOT run (no Redis, no App processes).
006 also opens real MCP SSE connections (uvicorn + the mcp client) to the gateway's ASGI app.

Usage: ENV=dev PYTHONPATH=src python tests/cache/t30_check.py <001|...|006>
       python tests/cache/t30_check.py 007diff [BASE]   (static half of t30-007)
Exit 0 = PASS, 1 = FAIL, 2 = refused/usage/blocked (no Postgres).
"""
import os
import sys

if os.environ.get("ENV", "dev") != "dev":
    print(f"ENV={os.environ['ENV']} refused (dev only)", file=sys.stderr)
    sys.exit(2)
os.environ["ENV"] = "dev"
os.environ["LATARNIA_JWT_SECRET"] = "t30-check-jwt-secret-0123456789-abcdef"
os.environ["LATARNIA_MCP"] = '{"enabled": true}'  # off by default; main.py builds the gateway only when on

DB_NAME = "latarnia_platform_t30_check"


def check(ok, msg):
    print(f"  {'ok  ' if ok else 'FAIL'} {msg}")
    return bool(ok)


class Env:
    def __init__(self):
        from pathlib import Path

        from fastapi.testclient import TestClient

        import latarnia.main as main
        from latarnia.managers.app_manager import (
            AppManifest, AppRegistryEntry, AppStatus, AppType)

        self.main = main
        print(f"  code under test: {Path(main.__file__).parent}")
        self.pg = main.pg_client
        if not self.pg.check_connectivity():
            print("BLOCKED: local dev Postgres not reachable")
            raise SystemExit(2)
        self.db = main.auth_db
        self.db.db_name = DB_NAME
        if self.pg.database_exists(DB_NAME):
            self.pg.drop_database(DB_NAME)
        assert self.db.initialize(), "scratch auth DB initialization failed"
        self.tokens = main.token_store
        self.gateway = main.mcp_gateway
        assert self.gateway is not None and self.gateway.token_store is self.tokens, \
            "main.py did not wire token_store into the MCP gateway"
        for name in ("app_a", "app_b"):
            m = AppManifest(name=name, type=AppType.SERVICE, description=name, version="1.0.0",
                            author="T30", main_file="app.py")
            main.app_manager.registry.register_app(AppRegistryEntry(
                app_id=name, name=name, type=AppType.SERVICE, description=name, version="1.0.0",
                status=AppStatus.RUNNING, path=Path("/nonexistent") / name, manifest=m))

        async def ping():
            return {"ok": True}
        main.app.add_api_route("/api/ping", ping)

        self.cookie = main.config_manager.config.auth.cookie_name
        self.client = TestClient(main.app, follow_redirects=False)  # no `with`: lifespan not run
        self.admin, self.admin_sess = self.user("t30admin", True)

    def close(self):
        self.pg.drop_database(DB_NAME)

    def user(self, name, su=False):
        u, _ = self.main.user_store.create_user(name, is_superuser=su)
        self.main.user_store.activate_user(u["id"])
        return u, self.main.session_store.create_session(u["id"])

    def grant(self, user, app, role):
        """A superuser sets the role through the real endpoint."""
        self.client.cookies.clear()
        r = self.client.post(f"/api/auth/roles/{app}", json={"role": role, "user_id": str(user["id"])},
                             cookies={self.cookie: self.admin_sess})
        assert r.status_code == 200, f"grant {role} on {app}: {r.status_code} {r.text}"
        now = self.main.role_store.get_role(user["id"], app)
        assert now == role, f"role in DB is {now}, wanted {role}"
        print(f"  -- role of {user['username']} on {app} := {role}")

    def mint(self, sess, scope):
        self.client.cookies.clear()
        r = self.client.post("/api/auth/tokens", json={"label": "t30", "app_scope": scope},
                             cookies={self.cookie: sess})
        assert r.status_code == 200, f"mint {scope}: {r.status_code} {r.text}"
        return r.json()["token"]

    def sql(self, stmt, *params):
        self.db.execute(stmt, params)
        print(f"  -- SQL {stmt}")

    def get(self, path, raw):
        self.client.cookies.clear()
        r = self.client.get(path, headers={"Authorization": f"Bearer {raw}"})
        return r.status_code, r.text[:80]

    def http(self, path, raw, want):
        code, body = self.get(path, raw)
        return check(code == want, f"GET {path} with token -> {want} (got {code} {body!r})")

    def authorize(self, raw):
        if not hasattr(self.tokens, "authorize"):
            check(False, "MachineTokenStore.authorize does not exist (pre-T-0030 code)")
            return {"missing": True}
        return self.tokens.authorize(raw)

    def role_is(self, raw, app, want):
        """authorize() and the MCP gateway must both report `want` for `app`."""
        got = ((self.authorize(raw) or {}).get("apps") or {}).get(app)
        ok = check(got == want, f"authorize()['apps'][{app!r}] == {want!r} (got {got!r})")
        claims = self.gateway._authorize_scope(scope_of(raw))
        mcp = self.gateway._role_for_app(claims, app) if claims is not None else None
        return check(mcp == want, f"MCP gateway role for {app} == {want!r} (got {mcp!r})") and ok

    def revoked(self, raw):
        row = self.db.query_one("SELECT revoked_at FROM machine_tokens WHERE token_hash = %s",
                                (self.main.jwt_auth.token_hash(raw),))
        assert row, "no machine_tokens row"
        return row["revoked_at"] is not None

    def bob_med(self):
        bob, s = self.user("bob")
        self.grant(bob, "app_a", "webUI-med")
        raw = self.mint(s, {"app_a": "webUI-med"})
        claims = self.main.jwt_auth.validate(raw)
        assert claims["apps"] == {"app_a": "webUI-med"} and not claims["super"], claims
        assert self.get("/api/apps/app_a", raw)[0] == 200, "precondition: fresh token must get 200"
        return bob, s, raw


def scope_of(raw):
    return {"type": "http", "headers": [(b"authorization", f"Bearer {raw}".encode())]}


def t001(e):
    bob, _, raw = e.bob_med()
    ok = e.role_is(raw, "app_a", "webUI-med")
    e.grant(bob, "app_a", "webUI-low")
    ok &= e.role_is(raw, "app_a", "webUI-low")
    ok &= e.http("/api/apps/app_a", raw, 200)
    return ok


def t002(e):
    bob, _, raw = e.bob_med()
    e.grant(bob, "app_a", "none")
    ok = e.http("/api/apps/app_a", raw, 403)
    code, _ = e.get("/api/apps", raw)
    e.client.cookies.clear()
    names = [a["name"] for a in e.client.get(
        "/api/apps", headers={"Authorization": f"Bearer {raw}"}).json().get("apps", [])]
    ok &= check(code == 200 and names == [], f"GET /api/apps lists no App (got {code} {names})")
    ok &= check(not e.revoked(raw), "token row is not revoked (cap applied on use)")
    return ok


def t003(e):
    bob, _, raw = e.bob_med()
    e.grant(bob, "app_a", "none")
    ok = e.role_is(raw, "app_a", "none")
    ok &= e.http("/api/apps/app_a", raw, 403)
    e.grant(bob, "app_a", "webUI-med")
    ok &= e.role_is(raw, "app_a", "webUI-med")
    ok &= e.http("/api/apps/app_a", raw, 200)
    for role in ("webUI-full", "full"):
        e.grant(bob, "app_a", role)
        ok &= e.role_is(raw, "app_a", "webUI-med")
    return ok


def t004(e):
    bob, _, raw = e.bob_med()
    ok = e.http("/api/ping", raw, 200)
    e.sql("UPDATE users SET is_active = FALSE WHERE id = %s", bob["id"])
    ok &= check(not e.revoked(raw), "token row is not revoked")
    ok &= e.http("/api/ping", raw, 401)
    got = e.authorize(raw)
    ok &= check(got is None, f"authorize() is None (got {got})")
    ok &= check(e.gateway._authorize_scope(scope_of(raw)) is None, "MCP gateway rejects it too (None)")
    e.sql("UPDATE users SET is_active = TRUE WHERE id = %s", bob["id"])
    ok &= e.http("/api/ping", raw, 200)
    return ok


def t005(e):
    carol, s = e.user("carol", True)
    raw = e.mint(s, {"app_a": "webUI-low"})
    ok = check(e.main.jwt_auth.validate(raw)["super"] is True, "minted token carries super = true")
    ok &= e.http("/api/apps/app_b", raw, 200)
    e.sql("UPDATE users SET is_superuser = FALSE WHERE id = %s", carol["id"])
    e.grant(carol, "app_a", "webUI-med")
    got = e.authorize(raw) or {}
    ok &= check(got.get("super") is False, f"authorize()['super'] is False (got {got.get('super')!r})")
    ok &= check(got.get("apps") == {"app_a": "webUI-low"}, f"apps == {{'app_a': 'webUI-low'}} (got {got.get('apps')})")
    ok &= e.http("/api/apps/app_b", raw, 403)
    ok &= e.http("/api/apps/app_a", raw, 200)
    return ok


def t006(e):
    gw = e.gateway
    bob, s, raw = e.bob_med()
    claims = gw._authorize_scope(scope_of(raw))
    ok = check(claims is not None and gw._in_scope(claims, "app_a") is True, "control: role webUI-med -> in scope")
    with LiveGateway(gw) as live:
        tools = live.tools(raw)
        ok &= check(tools == ["app_a.ping"], f"live SSE: tools listed = ['app_a.ping'] (got {tools})")
        e.grant(bob, "app_a", "none")
        claims = gw._authorize_scope(scope_of(raw))
        ok &= check(claims is not None and gw._in_scope(claims, "app_a") is False,
                    f"role none -> _in_scope(claims, 'app_a') == False (apps={claims and claims.get('apps')})")
        tools = live.tools(raw)
        ok &= check(tools == [], f"live SSE, new connection: no tools listed (got {tools})")
        e.grant(bob, "app_a", "webUI-med")
        listed = e.tokens.list_tokens(bob["id"])
        e.client.cookies.clear()
        r = e.client.delete(f"/api/auth/tokens/{listed[0]['id']}", cookies={e.cookie: s})
        ok &= check(r.status_code == 200 and e.revoked(raw), f"token revoked via DELETE (got {r.status_code})")
        ok &= check(gw._authorize_scope(scope_of(raw)) is None, "revoked token -> _authorize_scope is None")
        code = live.status(raw)
        ok &= check(code == 401, f"live SSE: revoked token -> 401 (got {code})")
    return ok


class LiveGateway:
    """The gateway's own ASGI app under uvicorn on loopback, with one indexed tool per App."""

    def __init__(self, gw):
        self.gw = gw

    def __enter__(self):
        import asyncio
        import socket
        import threading
        import time

        import uvicorn
        from latarnia.managers.mcp_gateway import ToolIndexEntry
        asgi = asyncio.run(self.gw.initialize())  # Apps have no mcp_info: empty index
        for app in ("app_a", "app_b"):
            self.gw._tool_index[f"{app}.ping"] = ToolIndexEntry(
                app_id=app, app_name=app, mcp_port=1, original_tool_name="ping",
                tool_schema={"name": f"{app}.ping", "description": "",
                             "inputSchema": {"type": "object", "properties": {}}})
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{sock.getsockname()[1]}/sse"
        self.server = uvicorn.Server(uvicorn.Config(asgi, lifespan="off", log_config=None,
                                                    timeout_graceful_shutdown=1))
        self.thread = threading.Thread(target=self.server.run, kwargs={"sockets": [sock]}, daemon=True)
        self.thread.start()
        deadline = time.time() + 10
        while not self.server.started:
            assert time.time() < deadline, "gateway server did not start"
            time.sleep(0.05)
        return self

    def __exit__(self, *exc):
        self.server.should_exit = True
        self.thread.join(5)

    def tools(self, raw):
        import asyncio

        from mcp.client.session import ClientSession
        from mcp.client.sse import sse_client

        async def run():
            async with sse_client(self.url, headers={"Authorization": f"Bearer {raw}"}) as (r, w):
                async with ClientSession(r, w) as session:
                    await session.initialize()
                    return sorted(t.name for t in (await session.list_tools()).tools)
        return asyncio.run(asyncio.wait_for(run(), 15))

    def status(self, raw):
        import httpx
        with httpx.stream("GET", self.url, headers={"Authorization": f"Bearer {raw}"}, timeout=5) as r:
            return r.status_code


def t007diff(base):
    """Pre-existing tests are unchanged: for every test file changed since BASE, each BASE test
    function is AST-identical once the construction-only keywords (user_store/role_store on
    MachineTokenStore, jwt_auth on JWTAuthMiddleware) are dropped, and the assert list of every
    BASE function (helpers and fixtures included) is identical. Changed helpers are printed."""
    import ast
    import difflib
    import subprocess

    def git(*a):
        return subprocess.run(["git", *a], check=True, capture_output=True, text=True).stdout

    class Norm(ast.NodeTransformer):
        def visit_Call(self, n):
            self.generic_visit(n)
            text = ast.unparse(n.func)
            drop = ()
            if text == "MachineTokenStore":
                drop = ("user_store", "role_store")
            elif text.endswith("add_middleware") and n.args and ast.unparse(n.args[0]) == "JWTAuthMiddleware":
                drop = ("jwt_auth",)
            n.keywords = [k for k in n.keywords if k.arg not in drop]
            return n

    def funcs(src):
        return {n.name: n for n in ast.walk(Norm().visit(ast.parse(src)))
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}

    ok = True
    status = [l.split("\t") for l in git("diff", "--name-status", base, "--", "tests").splitlines()]
    for st, path, *_ in status:
        if not path.endswith(".py") or st == "A":
            continue
        if st != "M":
            ok &= check(False, f"{path}: status {st}")
            continue
        b, c = funcs(git("show", f"{base}:{path}")), funcs(open(path).read())
        same = 0
        for name, node in b.items():
            if name not in c:
                ok &= check(False, f"{path}::{name} removed")
                continue
            asserts = [[ast.unparse(s) for s in ast.walk(f) if isinstance(s, ast.Assert)]
                       for f in (node, c[name])]
            if asserts[0] != asserts[1]:
                ok &= check(False, f"{path}::{name}: assertions changed")
            elif ast.dump(node) == ast.dump(c[name]):
                same += 1
            elif name.startswith("test_"):
                ok &= check(False, f"{path}::{name}: test body changed")
            else:
                print(f"  info {path}::{name} (helper, same assertions) changed:")
                for l in difflib.unified_diff(ast.unparse(node).splitlines(), ast.unparse(c[name]).splitlines(),
                                              lineterm="", n=0):
                    if not l.startswith(("---", "+++", "@@")):
                        print(f"         {l}")
        check(True, f"{path}: {same}/{len(b)} base functions identical; new: {len(set(c) - set(b))}")
    return ok


def main():
    if len(sys.argv) >= 2 and sys.argv[1] == "007diff":
        ok = t007diff(sys.argv[2] if len(sys.argv) > 2 else "dev")
        print(f"{'PASS' if ok else 'FAIL'} t30-007 (static: existing tests unchanged)")
        return 0 if ok else 1
    if len(sys.argv) != 2 or f"t{sys.argv[1]}" not in globals():
        print(__doc__)
        return 2
    n = sys.argv[1]
    e = None
    try:
        e = Env()
        ok = globals()[f"t{n}"](e)
    except AssertionError as exc:
        ok = check(False, f"{exc}")
    finally:
        if e is not None:
            e.close()
    print(f"{'PASS' if ok else 'FAIL'} t30-{n}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
