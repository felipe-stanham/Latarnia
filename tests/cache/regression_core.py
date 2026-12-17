"""TESTS.md entries that no pytest test and no other cached script runs, executed as worded:
linger warning, Combined Health, Web Dashboard endpoints, UI Integration (Streamlit), MCP Gateway,
MCP SSE Transport. In-process: lifespan off, managers mocked, SSE servers on free loopback ports.

Spec hash (tests/cache/regression_core.hash): sha256 of the entry lines named in T (TESTS.md order):
  ENV=dev .venv/bin/python tests/cache/regression_core.py hash
Usage: ENV=dev PYTHONPATH=src .venv/bin/python tests/cache/regression_core.py [test_name ...]
"""
import asyncio
import getpass
import hashlib
import importlib.util
import logging
import os
import re
import socket
import sys
import threading
import time
import traceback
from contextlib import ExitStack, asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

if os.environ.get("ENV", "dev") != "dev":
    sys.exit("dev only")
os.environ["ENV"] = "dev"
ROOT = Path(__file__).resolve().parents[2]
T = {}


def entry(f):
    T[f.__name__] = f
    return f


class Logs(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, r):
        self.lines.append((r.levelname, r.getMessage() + (repr(r.exc_info[1]) if r.exc_info else "")))


# -- linger ------------------------------------------------------------------------------------
@entry
def test_linger_warning_on_startup():
    from latarnia import main
    reg = MagicMock(); reg.get_all_apps.return_value = []
    am = MagicMock(registry=reg); am.discover_apps.return_value = 0
    sm = MagicMock(); sm.linger_enabled.return_value = False; sm.reconcile_running_units.return_value = 0
    rm = MagicMock(); rm.get_redis_metrics.return_value = {"status": "connected"}
    ev = MagicMock(start=AsyncMock(), stop=AsyncMock())
    hm = MagicMock(start_monitoring=AsyncMock(), stop_monitoring=AsyncMock())
    h = Logs(); lg = logging.getLogger("latarnia.main"); lg.addHandler(h)
    names = dict(setup_logging=MagicMock(), redis_monitor=rm, pg_client=MagicMock(), auth_db=MagicMock(),
                 app_manager=am, service_manager=sm, event_subscriber=ev, health_monitor=hm,
                 caddy_manager=MagicMock(), subprocess_launcher=MagicMock(), streamlit_manager=MagicMock(),
                 mcp_gateway=None, _cleanup_orphaned_apps=AsyncMock(return_value=0))

    async def go():
        async with main.lifespan(main.app):
            pass
    try:
        with ExitStack() as st:
            for k, v in names.items():
                st.enter_context(patch.object(main, k, v))
            st.enter_context(patch("platform.system", return_value="Linux"))
            asyncio.run(go())
    finally:
        lg.removeHandler(h)
    u = getpass.getuser()
    assert any(l == "WARNING" and u in m and f"loginctl enable-linger {u}" in m for l, m in h.lines), h.lines


# -- combined health ---------------------------------------------------------------------------
def _hm(app, systemd, status, message="ok"):
    from latarnia.managers.app_manager import AppStatus
    from latarnia.managers.health_monitor import HealthCheckResult, HealthMonitor
    am = MagicMock()
    am.registry.get_app.return_value = NS(status=AppStatus.RUNNING, runtime_info=NS(error_message=None))
    hm = HealthMonitor(MagicMock(), am, MagicMock(env="tst"))
    hm.health_results[app] = HealthCheckResult(app_id=app, status=status, message=message)
    with patch.object(HealthMonitor, "get_systemd_states", return_value={app: systemd}), \
            patch("latarnia.managers.health_monitor.platform.system", return_value="Linux"):
        return hm.get_overall_status(app)


@entry
def test_combined_health_stopped_shows_red():
    from latarnia.managers.health_monitor import HealthStatus
    r = _hm("example_full_app", "inactive", HealthStatus.GOOD)
    assert r["overall_status"] == "grey" and r["detail"] == "stopped", r
    r = _hm("example_full_app", "failed", HealthStatus.GOOD)
    assert r["overall_status"] == "red", r


@entry
def test_combined_health_active_but_health_error():
    from latarnia.managers.health_monitor import HealthStatus
    r = _hm("app_a", "active", HealthStatus.ERROR, "redis down")
    assert r["overall_status"] == "red" and "redis down" in r["detail"], r


@entry
def test_combined_health_active_good_to_green():
    from latarnia.managers.health_monitor import HealthStatus
    r = _hm("app_a", "active", HealthStatus.GOOD)
    assert r["overall_status"] == "green", r


# -- endpoints (TestClient, lifespan off; caller = superuser Machine Token) ----------------------
def call(method, path, **fakes):
    from fastapi.testclient import TestClient
    from latarnia import main
    with ExitStack() as st:
        st.enter_context(patch.object(main.token_store, "authorize",
                                      return_value={"sub": "u1", "super": True, "apps": {}}))
        for k, v in fakes.items():
            st.enter_context(patch.object(main, k, v))
        return TestClient(main.app, follow_redirects=False).request(
            method, path, headers={"Authorization": "Bearer x"})


def registry(apps):
    r = MagicMock(); r.get_app.side_effect = apps.get; r.get_all_apps.return_value = list(apps.values())
    return NS(registry=r)


def app_fake(app_id, name, **kw):
    e = MagicMock(app_id=app_id, **kw); e.name = name
    e.to_dict.return_value = {"app_id": app_id, "name": name}
    return e


@entry
def test_api_apps_returns_overall_status():
    hm = MagicMock(); hm.get_overall_status.return_value = {"overall_status": "yellow", "detail": "starting"}
    r = call("GET", "/api/apps", app_manager=registry({"app_x": app_fake("app_x", "app_x")}), health_monitor=hm)
    a = r.json()["apps"][0]
    assert (a["overall_status"], a["overall_status_detail"]) == ("yellow", "starting"), a
    hm.get_overall_status.assert_called_with("app_x")


def _health(redis):
    sm, rm, pg = MagicMock(), MagicMock(), MagicMock()
    sm.get_hardware_metrics.return_value = {"cpu": {"usage_percent": 30}, "memory": {"percent": 50},
                                            "disk": {"percent": 40}}
    rm.get_redis_metrics.return_value = {"status": redis}
    pg.get_postgres_metrics.return_value = {"status": "connected"}  # the entry is about Redis only
    r = call("GET", "/health", system_monitor=sm, redis_monitor=rm, pg_client=pg)
    assert r.status_code == 200, r.text
    return r.json()


@entry
def test_health_endpoint():
    b = _health("connected")
    assert b["health"] == "good" and b["message"] == "System operational", b
    assert b["extra_info"]["config_loaded"] is True, b


@entry
def test_health_endpoint_redis_down():
    b = _health("error")
    assert b["health"] == "error" and "Redis connection failed" in b["message"], b


@entry
def test_root_endpoint():
    r = call("GET", "/")
    assert (r.status_code, r.headers["location"]) == (302, "/dashboard"), (r.status_code, r.headers)


@entry
def test_get_all_apps_endpoint():
    hm = MagicMock(); hm.get_overall_status.return_value = {"overall_status": "green", "detail": None}
    r = call("GET", "/api/apps", app_manager=registry({"test-1": app_fake("test-1", "test")}), health_monitor=hm)
    b = r.json()
    assert r.status_code == 200 and b["total_count"] == 1 and len(b["apps"]) == 1, r.text


@entry
def test_get_app_not_found():
    r = call("GET", "/api/apps/nonexistent", app_manager=registry({}))
    assert r.status_code == 404, r.text


@entry
def test_system_metrics_endpoint():
    sm = MagicMock(); sm.get_system_summary.return_value = {"status": "good", "cpu": 30}
    r = call("GET", "/api/system/metrics", system_monitor=sm)
    assert r.status_code == 200 and r.json()["status"] == "good", r.text


@entry
def test_streamlit_launch_non_streamlit_app():
    r = call("POST", "/api/apps/svc-1/streamlit/launch",
             app_manager=registry({"svc-1": app_fake("svc-1", "svc", type="service")}), streamlit_manager=MagicMock())
    assert (r.status_code, r.json()["detail"]) == (400, "App is not a Streamlit app"), r.text


@entry
def test_streamlit_launch_app_not_found():
    r = call("POST", "/api/apps/nonexistent/streamlit/launch", app_manager=registry({}),
             streamlit_manager=MagicMock())
    assert r.status_code == 404, r.text


@entry
def test_streamlit_touch_extends_ttl():
    from latarnia.managers.streamlit_manager import StreamlitManager
    m = StreamlitManager(MagicMock(), MagicMock(), MagicMock())
    m.processes["st-1"] = {"last_accessed": datetime.now() - timedelta(minutes=5)}
    m.touch_app("st-1")
    assert abs((datetime.now() - m.processes["st-1"]["last_accessed"]).total_seconds()) < 2


# -- MCP gateway -------------------------------------------------------------------------------
@entry
def test_mcp_config_defaults():
    from latarnia.core.config import MCPConfig
    c = MCPConfig()
    assert (c.enabled, c.transport, c.gateway_path, c.tool_sync_interval_seconds) == (False, "sse", "/mcp", 300), c


def mcp_app(name="app_name", healthy=True, port=9001):
    return NS(app_id=name, name=name,
              mcp_info=NS(enabled=True, healthy=healthy, mcp_port=port, registered_tools=[], last_tool_sync=None))


def gateway(*apps):
    from latarnia.managers.mcp_gateway import MCPGateway
    return MCPGateway(MagicMock(), registry({a.app_id: a for a in apps}))


def idx(app, tool, port=9001):
    from latarnia.managers.mcp_gateway import ToolIndexEntry
    return ToolIndexEntry(app, app, port, tool, {"name": f"{app}.{tool}", "description": "",
                                                 "inputSchema": {"type": "object", "properties": {}}})


def fill(gw, *pairs):
    for a, t in pairs:
        gw._tool_index[f"{a}.{t}"] = idx(a, t)


def mcp_client(**results):
    """Patch mcp's sse_client and ClientSession; the session mock is yielded."""
    sess = MagicMock(initialize=AsyncMock(), **{k: AsyncMock(return_value=v) for k, v in results.items()})
    urls = []

    @asynccontextmanager
    async def sse(url, **kw):
        urls.append(url)
        yield None, None

    @asynccontextmanager
    async def session(*a, **kw):
        yield sess
    st = ExitStack()
    st.enter_context(patch("mcp.client.sse.sse_client", sse))
    st.enter_context(patch("mcp.client.session.ClientSession", session))
    return st, sess, urls


@entry
def test_mcp_gateway_tool_index_build():
    from mcp import types as t
    tools = [t.Tool(name=n, description=n, inputSchema={"type": "object"}) for n in ("get_time", "echo")]
    gw = gateway(mcp_app())
    st, _, urls = mcp_client(list_tools=NS(tools=tools))
    with st:
        asyncio.run(gw._build_tool_index())
    assert set(gw._tool_index) == {"app_name.get_time", "app_name.echo"}, gw._tool_index
    assert urls and all(":9001/" in u for u in urls), urls


@entry
def test_mcp_gateway_tool_index_skips_unhealthy():
    gw = gateway(mcp_app(healthy=False))
    asyncio.run(gw._build_tool_index())
    assert gw._tool_index == {}


@entry
def test_mcp_gateway_list_tools():
    from mcp.types import Tool
    gw = gateway(); fill(gw, ("a", "one"), ("a", "two"), ("b", "one"))
    r = gw._handle_list_tools()
    assert len(r) == 3 and all(isinstance(x, Tool) for x in r), r
    assert {x.name for x in r} == {"a.one", "a.two", "b.one"}, r


@entry
def test_mcp_gateway_call_tool_success():
    from mcp.types import CallToolResult, TextContent
    gw = gateway(mcp_app("crm")); fill(gw, ("crm", "add_contact"))
    st, sess, urls = mcp_client(call_tool=CallToolResult(content=[TextContent(type="text", text="id=42")]))
    with st:
        r = asyncio.run(gw._handle_call_tool("crm.add_contact", {"name": "Alice"}))
    assert r[0].text == "id=42" and ":9001/" in urls[0], (r, urls)
    sess.call_tool.assert_awaited_with("add_contact", {"name": "Alice"})


def _one_text(r, want):
    from mcp.types import TextContent
    assert len(r) == 1 and isinstance(r[0], TextContent) and want in r[0].text, r


@entry
def test_mcp_gateway_call_tool_unknown():
    _one_text(asyncio.run(gateway()._handle_call_tool("unknown.tool", {})), "Error: Unknown tool")


@entry
def test_mcp_gateway_call_tool_unhealthy():
    gw = gateway(mcp_app("crm", healthy=False)); fill(gw, ("crm", "add_contact"))
    _one_text(asyncio.run(gw._handle_call_tool("crm.add_contact", {})), "Error: App 'crm' is currently unavailable")


@entry
def test_mcp_gateway_on_app_started():
    a = mcp_app("crm"); gw = gateway(a)
    with patch.object(gw, "_fetch_tools_from_app", AsyncMock(return_value=[idx("crm", "x"), idx("crm", "y")])):
        asyncio.run(gw.on_app_started("crm"))
    assert len(gw._tool_index) == 2 and a.mcp_info.registered_tools == ["x", "y"], (gw._tool_index, a)
    gw.app_manager.registry.update_app.assert_called_with("crm", mcp_info=a.mcp_info)


@entry
def test_mcp_gateway_on_app_stopped():
    gw = gateway(mcp_app("crm")); fill(gw, ("crm", "x"), ("crm", "y"))
    asyncio.run(gw.on_app_stopped("crm"))
    assert gw._tool_index == {}


@entry
def test_mcp_backward_compat_pass():
    from latarnia.managers.mcp_gateway import MCPGateway
    r = MCPGateway.check_backward_compatibility(["search", "add", "delete"], ["search", "add", "delete", "export"])
    assert r == (True, []), r


@entry
def test_mcp_backward_compat_fail():
    from latarnia.managers.mcp_gateway import MCPGateway
    r = MCPGateway.check_backward_compatibility(["search", "add", "delete"], ["search", "add"])
    assert r == (False, ["delete"]), r


# -- MCP SSE transport -------------------------------------------------------------------------
class Server:
    """uvicorn on a free loopback port in a background thread; its log lines are kept."""

    def __init__(self, app):
        import uvicorn
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0)); self.port = s.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}/sse"
        self.srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="info",
                                                 log_config=None, timeout_graceful_shutdown=2))
        self.thread = threading.Thread(target=self.srv.run, daemon=True)
        self.logs = Logs()

    def __enter__(self):
        for n in ("uvicorn.error", "uvicorn.access"):
            logging.getLogger(n).addHandler(self.logs)
        self.thread.start()
        for _ in range(100):
            if self.srv.started:
                return self
            time.sleep(0.05)
        raise RuntimeError("uvicorn did not start")

    def __exit__(self, *a):
        self.srv.should_exit = True; self.thread.join(10)
        for n in ("uvicorn.error", "uvicorn.access"):
            logging.getLogger(n).removeHandler(self.logs)
        assert not self.thread.is_alive(), "server did not stop"


def _example():
    spec = importlib.util.spec_from_file_location("mcp_server_example", ROOT / "examples/mcp_server_example.py")
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    return m._build_mcp_app()


def _first_line(url):
    import httpx
    with httpx.stream("GET", url, timeout=3) as r:
        line = next(r.iter_lines())
        assert r.status_code == 200 and line.startswith("event: endpoint"), (r.status_code, line)


@entry
def test_mcp_sse_endpoint_connects():
    with Server(_example()) as s:
        _first_line(s.url)


@entry
def test_mcp_sse_session_no_errors():
    from mcp import ClientSession
    from mcp.client.sse import sse_client

    async def go(url):
        async with sse_client(url) as (r, w), ClientSession(r, w) as c:
            await c.initialize()
            return {t.name for t in (await c.list_tools()).tools}
    with Server(_example()) as s:
        names = asyncio.run(go(s.url)); time.sleep(0.5)
        bad = [m for _, m in s.logs.lines if re.search(r"TypeError|\b500\b", m)]
    assert s.logs.lines, "no uvicorn log captured"
    assert {"get_time", "echo"} <= names and not bad, (names, bad)


@entry
def test_mcp_gateway_sse_endpoint_connects():
    with Server(asyncio.run(gateway().initialize())) as s:
        _first_line(s.url)


if __name__ == "__main__":
    args = sys.argv[1:]
    if args == ["hash"]:
        lines = [l for l in (ROOT / "TESTS.md").read_text().splitlines()
                 if (m := re.match(r"- \*\*(test_\w+)", l)) and m[1] in T]
        assert len(lines) == len(T), "an entry is missing from TESTS.md"
        print(hashlib.sha256("\n".join(lines).encode() + b"\n").hexdigest()); sys.exit()
    fails = 0
    for n in args or T:
        try:
            T[n](); print("PASS", n)
        except Exception as e:
            fails += 1; print("FAIL", n, type(e).__name__, str(e)[:400])
            traceback.print_exc()
    print(f"regression_core: {len(args or T) - fails} passed, {fails} failed"); sys.stdout.flush()
    os._exit(1 if fails else 0)
