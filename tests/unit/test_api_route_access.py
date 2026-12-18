"""T-0032: every `/api/*` route checks the caller's role.

Requests go through `TestClient(main.app)` (never entered as a context manager,
so the real lifespan does not run) with every manager the handlers use replaced
by a fake, so no test starts, stops, deletes or reads anything on this machine.
The caller is a browser session or a Machine Token; the identity stores are
faked on the instances `JWTAuthMiddleware` and the handlers already hold.

Groups, as in the task:
  - SUPERUSER_ROUTES: only a superuser reaches the handler.
  - FULL_ROUTES:      role `full` on the App (superuser counts as `full`).
  - ANY_ROLE_ROUTES:  any role other than `none` on the App.
  - listings:         each caller gets only the Apps where their role is not `none`.
"""
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.testclient import TestClient

from latarnia import main as main_module
from latarnia.caddy import CaddyConfigManager
from latarnia.core.pg_client import PgClient
from latarnia.core.redis_client import RedisHealthMonitor
from latarnia.managers import PortManager, ServiceManager
from latarnia.managers.health_monitor import HealthMonitor
from latarnia.managers.mcp_gateway import MCPGateway
from latarnia.managers.secret_manager import SecretManager
from latarnia.managers.streamlit_manager import StreamlitManager
from latarnia.managers.subprocess_launcher import SubprocessLauncher
from latarnia.utils.system_monitor import SystemMonitor

KINDS = ("session", "token")

# (method, path) -> the faked calls of which at least one proves the handler ran.
# An empty tuple means the handler has no manager call to observe.
SUPERUSER_ROUTES = {
    ("GET", "/api/system/metrics"): ("system_monitor.get_system_summary",),
    ("GET", "/api/system/redis"): ("redis_monitor.get_redis_metrics",),
    ("GET", "/api/system/postgres"): ("pg_client.get_postgres_metrics",),
    ("GET", "/api/config"): (),
    ("POST", "/api/apps/discover"): ("app_manager.discover_apps",),
    ("POST", "/api/apps/{app_id}/prepare"): ("app_manager.prepare_app",),
    ("DELETE", "/api/apps/{app_id}"): ("app_manager.unregister_app",),
    # Shadowed by GET /api/apps/{app_id} (declared first), so the guard never
    # runs: every caller gets that route's 404 ("App statistics not found").
    ("GET", "/api/apps/statistics"): (),
    ("GET", "/api/ports"): ("port_manager.get_allocated_ports",),
    ("GET", "/api/ports/available"): ("port_manager.get_available_ports",),
    # The handler calls `port_manager.get_statistics`, which does not exist
    # (the method is `get_port_statistics`): the handler answers 500 today.
    ("GET", "/api/ports/statistics"): (),
    ("POST", "/api/ports/cleanup"): ("port_manager.cleanup_stale_allocations",),
    ("POST", "/api/services/{app_id}/create"): ("service_manager.create_service_file",),
    ("POST", "/api/services/{app_id}/enable"): ("service_manager.enable_service",),
    ("POST", "/api/services/{app_id}/disable"): ("service_manager.disable_service",),
    ("DELETE", "/api/services/{app_id}"): ("service_manager.remove_service",),
    ("GET", "/api/services/statistics"): ("service_manager.get_service_statistics",),
    ("POST", "/api/health/start"): ("health_monitor.start_monitoring",),
    ("POST", "/api/health/stop"): ("health_monitor.stop_monitoring",),
    ("GET", "/api/health/status"): ("health_monitor.is_monitoring",),
    ("GET", "/api/health/statistics"): ("health_monitor.get_health_statistics",),
    ("PUT", "/api/health/config"): ("health_monitor.update_config",),
    ("GET", "/api/secrets"): ("secret_manager.list_secrets",),
    ("GET", "/api/mcp/status"): ("mcp_gateway.get_status",),
}
SHADOWED = {("GET", "/api/apps/statistics")}

# Process routes go through `pick_launcher`: the subprocess launcher on Darwin,
# the Service Manager on Linux.
FULL_ROUTES = {
    ("POST", "/api/services/{app_id}/start"): ("service_manager.start_service",),
    ("POST", "/api/services/{app_id}/stop"): ("service_manager.stop_service",),
    ("POST", "/api/services/{app_id}/restart"): ("service_manager.restart_service",),
    ("GET", "/api/services/{app_id}/logs"): ("service_manager.get_service_logs",),
    ("GET", "/api/apps/{app_id}/logs"): ("service_manager.get_service_logs", "logs_dir"),
    ("POST", "/api/apps/{app_id}/process/start"): (
        "service_manager.start_service", "subprocess_launcher.start_service"),
    ("POST", "/api/apps/{app_id}/process/stop"): (
        "service_manager.stop_service", "subprocess_launcher.stop_service"),
    ("POST", "/api/apps/{app_id}/process/restart"): (
        "service_manager.restart_service", "subprocess_launcher.restart_service"),
    # The fake Apps are Service Apps, so the handler answers 400 after its checks.
    ("POST", "/api/apps/{app_id}/streamlit/launch"): (),
    ("POST", "/api/apps/{app_id}/streamlit/stop"): ("streamlit_manager.stop_streamlit_app",),
    ("POST", "/api/apps/{app_id}/streamlit/touch"): ("streamlit_manager.touch_app",),
}

ANY_ROLE_ROUTES = {
    ("GET", "/api/services/{app_id}/status"): ("service_manager.get_service_status",),
    ("GET", "/api/health/{app_id}"): ("health_monitor.get_health_status",),
    ("GET", "/api/apps/{app_id}/process/info"): ("subprocess_launcher.get_process_info",),
}

ALL_GUARDED = {**SUPERUSER_ROUTES, **FULL_ROUTES, **ANY_ROLE_ROUTES}

# Routes under /api/ without one of the three dependencies, each with the reason
# its access is still checked.
UNGUARDED_ALLOWED = {
    # The handler checks access itself.
    ("GET", "/api/apps/{app_id}"): "handler calls _app_access_headers (T-0022)",
    ("GET", "/api/apps/{app_id}/ui/resources"): "handler calls _app_access_headers (T-0023)",
    ("GET", "/api/apps/{app_id}/ui/{resource}"): "handler calls _app_access_headers (T-0023)",
    ("GET", "/api/apps/{app_id}/ui/{resource}/{item_id}"): "handler calls _app_access_headers (T-0023)",
    ("GET", "/api/logs/latarnia"): "handler calls _require_superuser",
    ("POST", "/api/system/restart"): "handler calls _require_superuser",
    ("GET", "/api/docs/apps/{app_name}"): "handler checks the caller's role on the App (T-0020)",
    ("GET", "/api/docs/apps/{app_name}/{kind}"): "handler checks the caller's role on the App (T-0020)",
    ("GET", "/api/auth/users"): "handler calls _require_superuser",
    ("POST", "/api/auth/users"): "handler calls _require_superuser",
    ("DELETE", "/api/auth/users/{user_id}"): "handler calls _require_superuser",
    ("POST", "/api/auth/users/{user_id}/deactivate"): "handler calls _require_superuser",
    ("POST", "/api/auth/users/{user_id}/activate"): "handler calls _require_superuser",
    ("POST", "/api/auth/users/{user_id}/setup-token"): "handler calls _require_superuser",
    ("GET", "/api/auth/roles/all"): "handler calls _require_superuser",
    ("POST", "/api/auth/roles/{app_name}"): "handler calls _require_superuser",
    ("POST", "/api/auth/tokens"): "any user; a token never carries more than its owner's role (T-0025)",
    # It only returns the caller's own data.
    ("GET", "/api/auth/roles"): "returns only the caller's own roles",
    ("GET", "/api/auth/tokens"): "returns only the caller's own tokens",
    ("DELETE", "/api/auth/tokens/{token_id}"): "revokes only the caller's own token",
    ("GET", "/api/activity/recent"): (
        "session: only events of Apps where the caller holds `full`; "
        "a non-superuser Machine Token gets an empty list"),
    ("GET", "/api/apps"): "listing: _visible_app_ids",
    ("GET", "/api/apps/type/{app_type}"): "listing: _visible_app_ids",
    ("GET", "/api/apps/status/{status}"): "listing: _visible_app_ids",
    ("GET", "/api/services"): "listing: _visible_app_ids",
    ("GET", "/api/health"): "listing: _visible_app_ids",
    ("GET", "/api/streamlit/running"): "listing: _visible_app_ids",
    ("GET", "/api/mcp/tools"): "listing: _visible_app_ids",
}

APP_IDS = {"app_a": "app_a-id", "app_b": "app_b-id"}
STALE_ID = "gone-id"  # in a manager's listing, but no longer in the App Registry


# ---------------------------------------------------------------------------
# Fakes and callers
# ---------------------------------------------------------------------------

class Platform:
    """The faked managers behind `main`, a client, and caller identities."""

    MANAGERS = ("service_manager", "health_monitor", "port_manager", "streamlit_manager",
                "subprocess_launcher", "secret_manager", "mcp_gateway", "caddy_manager",
                "system_monitor", "redis_monitor", "pg_client")
    APP_MANAGER_METHODS = ("discover_apps", "prepare_app", "unregister_app",
                           "get_orphaned_apps", "get_app_statistics")

    def __init__(self, monkeypatch, tmp_path):
        self.monkeypatch = monkeypatch
        m = main_module
        entries = {}
        for name, app_id in APP_IDS.items():
            entry = MagicMock()
            entry.name, entry.app_id, entry.type = name, app_id, "service"
            entry.path = tmp_path / name
            entry.runtime_info.assigned_port = 8101
            entry.to_dict.return_value = {"name": name, "app_id": app_id}
            entries[app_id] = entry
        every = list(entries.values())

        registry = MagicMock()
        registry.get_app.side_effect = entries.get
        registry.get_all_apps.return_value = every
        registry.get_apps_by_type.return_value = every
        registry.get_apps_by_status.return_value = every
        self.app_manager = SimpleNamespace(
            registry=registry,
            discover_apps=MagicMock(return_value=0),
            prepare_app=MagicMock(return_value=True),
            unregister_app=MagicMock(return_value=True),
            get_orphaned_apps=MagicMock(return_value=[]),
            get_app_statistics=MagicMock(return_value={}),
        )

        def status(**fields):
            fake = MagicMock()
            fake.to_dict.return_value = {"fake": True, **fields}
            return fake

        ids_with_stale = [*APP_IDS.values(), STALE_ID]

        self.service_manager = MagicMock(spec=ServiceManager)
        self.service_manager.start_service.return_value = True
        self.service_manager.stop_service.return_value = True
        self.service_manager.restart_service.return_value = True
        self.service_manager.create_service_file.return_value = True
        self.service_manager.enable_service.return_value = True
        self.service_manager.disable_service.return_value = True
        self.service_manager.remove_service.return_value = True
        self.service_manager.get_service_logs.return_value = ["a log line"]
        self.service_manager.get_service_status.return_value = status()
        self.service_manager.get_service_statistics.return_value = {}
        self.service_manager.get_all_service_statuses.return_value = {
            app_id: status() for app_id in ids_with_stale}

        self.health_monitor = MagicMock(spec=HealthMonitor)
        self.health_monitor.get_overall_status.return_value = {
            "overall_status": "green", "detail": None}
        self.health_monitor.get_health_status.return_value = status()
        self.health_monitor.get_health_statistics.return_value = {}
        self.health_monitor.is_monitoring.return_value = True
        self.health_monitor.get_all_health_statuses.return_value = {
            app_id: status() for app_id in ids_with_stale}

        self.port_manager = MagicMock(spec=PortManager)
        self.port_manager.get_allocated_ports.return_value = []
        self.port_manager.get_available_ports.return_value = [8101]
        self.port_manager.cleanup_stale_allocations.return_value = 0

        self.streamlit_manager = MagicMock(spec=StreamlitManager)
        self.streamlit_manager.stop_streamlit_app.return_value = True
        self.streamlit_manager.get_running_apps.return_value = {
            app_id: {"port": 8501} for app_id in ids_with_stale}

        self.subprocess_launcher = MagicMock(spec=SubprocessLauncher)
        self.subprocess_launcher.start_service.return_value = True
        self.subprocess_launcher.stop_service.return_value = True
        self.subprocess_launcher.restart_service.return_value = True
        self.subprocess_launcher.get_process_info.return_value = {"pid": 1}

        self.secret_manager = MagicMock(spec=SecretManager)
        self.secret_manager.env = "dev"
        self.secret_manager.list_secrets.return_value = []

        self.mcp_gateway = MagicMock(spec=MCPGateway)
        self.mcp_gateway.on_app_started.return_value = True
        self.mcp_gateway.get_status.return_value = {"enabled": True}
        self.mcp_gateway.get_tool_index.return_value = {
            f"{name}.tool": {"app_id": app_id, "app_name": name}
            for name, app_id in [*APP_IDS.items(), ("gone", STALE_ID)]}

        self.caddy_manager = MagicMock(spec=CaddyConfigManager)
        self.system_monitor = MagicMock(spec=SystemMonitor)
        self.system_monitor.get_system_summary.return_value = {}
        self.redis_monitor = MagicMock(spec=RedisHealthMonitor)
        self.redis_monitor.get_redis_metrics.return_value = {}
        self.pg_client = MagicMock(spec=PgClient)
        self.pg_client.get_postgres_metrics.return_value = {}

        # `GET /api/apps/{app_id}/logs` reads from the logs dir on macOS.
        self.logs_dir = MagicMock(return_value=tmp_path)
        monkeypatch.setattr(m.config_manager, "get_logs_dir", self.logs_dir)

        monkeypatch.setattr(m, "app_manager", self.app_manager)
        for name in self.MANAGERS:
            monkeypatch.setattr(m, name, getattr(self, name))

        self.client = TestClient(m.app, raise_server_exceptions=False)
        self.cookie_name = m.config_manager.config.auth.cookie_name

    # -- callers -----------------------------------------------------------

    def caller(self, kind, *, superuser=False, roles=None):
        """Configure a caller of `kind` and return the headers that carry it."""
        m = main_module
        roles = dict(roles or {})
        if kind == "token":
            claims = {"sub": "u-token", "super": superuser, "apps": roles}
            self.monkeypatch.setattr(
                m.token_store, "authorize", lambda raw: claims if raw == "tok" else None)
            return {"Authorization": "Bearer tok"}
        user = self.user = {"id": "u-session", "username": "u", "is_active": True,
                            "is_superuser": superuser}
        self.monkeypatch.setattr(
            m.session_store, "validate_session",
            lambda token: "u-session" if token == "sess" else None)
        self.monkeypatch.setattr(
            m.user_store, "get_user_by_id", lambda uid: user if uid == "u-session" else None)
        self.monkeypatch.setattr(m.role_store, "get_role", lambda uid, app: roles.get(app, "none"))
        self.monkeypatch.setattr(m.role_store, "get_all_roles", lambda uid: roles)
        return {"Cookie": f"{self.cookie_name}=sess"}

    # -- requests ----------------------------------------------------------

    def send(self, route, headers=None, app="app_a"):
        method, path = route
        app_id = APP_IDS.get(app, app)
        return self.client.request(
            method, path.replace("{app_id}", app_id), headers=headers or {},
            json={} if method == "PUT" else None)

    # -- observing the fakes ----------------------------------------------

    def _mock(self, dotted):
        obj = self
        for part in dotted.split("."):
            obj = getattr(obj, part)
        return obj

    def calls(self):
        """Every recorded call on the fakes that act or read logs, registry lookups excluded."""
        recorded = []
        for name in self.MANAGERS:
            recorded += getattr(self, name).mock_calls
        for name in self.APP_MANAGER_METHODS:
            recorded += getattr(self.app_manager, name).mock_calls
        recorded += self.logs_dir.mock_calls
        return recorded

    def reset(self):
        for name in self.MANAGERS:
            getattr(self, name).reset_mock()
        for name in self.APP_MANAGER_METHODS:
            getattr(self.app_manager, name).reset_mock()
        self.logs_dir.reset_mock()

    def reached(self, route, effects):
        return any(self._mock(effect).called for effect in effects)


@pytest.fixture
def platform(monkeypatch, tmp_path):
    return Platform(monkeypatch, tmp_path)


def _wrong_status(platform, groups, headers, app, expected):
    """Routes of `groups` whose status for `app` differs from `expected(route)`."""
    wrong = []
    for route in groups:
        status = platform.send(route, headers, app).status_code
        if status != expected(route):
            wrong.append(f"{route[0]} {route[1]} -> {status}")
    return wrong


def _not_reached(platform, groups, headers, app):
    """Routes of `groups` that a permitted caller does not get through to the handler."""
    failed = []
    for route, effects in groups.items():
        platform.reset()
        status = platform.send(route, headers, app).status_code
        if status in (401, 403) or (effects and not platform.reached(route, effects)):
            failed.append(f"{route[0]} {route[1]} -> {status}")
    return failed


def _denied(route):
    """Status of a caller who is not allowed: 403, or the shadowing route's 404."""
    return 404 if route in SHADOWED else 403


# ---------------------------------------------------------------------------
# t32-001: completeness
# ---------------------------------------------------------------------------

def _guards_by_route(app):
    """{(method, path): [guards of each route declared for it]} for every route
    that can answer a request under /api/, whatever its type."""
    guards = (main_module.require_superuser_access, main_module.require_app_full,
              main_module.require_app_access)
    found = {}
    for route in app.routes:
        path = getattr(route, "path", "")
        # "/{...}" and a root mount ("") can also match /api/...
        if not (path.startswith("/api") or path.startswith("/{") or path == ""):
            continue
        dependant = getattr(route, "dependant", None)
        used = [d.call for d in dependant.dependencies if d.call in guards] if dependant else []
        # Mount and WebSocket routes have no methods: report them by type name.
        methods = set(getattr(route, "methods", None) or {type(route).__name__})
        if "GET" in methods:
            methods.discard("HEAD")
        for method in sorted(methods):
            found.setdefault((method, path), []).append(used)
    return found


def _completeness(app, allowed):
    """(routes to fix, allowed entries naming a route that does not exist).

    A route is to fix when it has no guard and is not in `allowed`, or when its
    method and path are declared more than once: the first declaration answers,
    so a duplicate could replace a guarded or allowed route with an open one.
    """
    found = _guards_by_route(app)
    to_fix = []
    for (method, path), declared in found.items():
        if len(declared) > 1:
            to_fix.append(f"{method} {path} (declared {len(declared)} times)")
        elif not declared[0] and (method, path) not in allowed:
            to_fix.append(f"{method} {path}")
    stale = [f"{m} {p}" for (m, p) in allowed if (m, p) not in found]
    return to_fix, stale


def test_every_api_route_is_guarded_or_listed():
    to_fix, stale = _completeness(main_module.app, UNGUARDED_ALLOWED)
    assert to_fix == []
    assert stale == []


async def _open_handler():
    return {}


def _include_router(app):
    inner = APIRouter(prefix="/zz-router")
    inner.add_api_route("/open", _open_handler, methods=["GET"])
    outer = APIRouter()
    outer.include_router(inner)
    app.include_router(outer, prefix="/api")


def _declare_first(path):
    """Declare an open GET `path` before every other route, so it answers."""
    def add(app):
        app.add_api_route(path, _open_handler, methods=["GET"])
        app.router.routes.insert(0, app.router.routes.pop())
    return add


# How an open route can be added -> what the completeness check reports.
OPEN_ROUTES = {
    "add_api_route": (
        lambda app: app.add_api_route("/api/zz-unguarded", _open_handler, methods=["GET"]),
        "GET /api/zz-unguarded"),
    "include_router": (_include_router, "GET /api/zz-router/open"),
    "starlette_route": (
        lambda app: app.add_route("/api/zz-plain", _open_handler), "GET /api/zz-plain"),
    "mount": (lambda app: app.mount("/api/zz-sub", FastAPI()), "Mount /api/zz-sub"),
    "root_mount": (lambda app: app.mount("/", FastAPI()), "Mount "),
    "websocket": (
        lambda app: app.add_api_websocket_route("/api/zz-ws", _open_handler),
        "APIWebSocketRoute /api/zz-ws"),
    "head_only": (
        lambda app: app.add_api_route("/api/zz-head", _open_handler, methods=["HEAD"]),
        "HEAD /api/zz-head"),
    "catch_all": (
        lambda app: app.add_api_route("/{p:path}", _open_handler, methods=["GET"]),
        "GET /{p:path}"),
    "catch_all_api": (
        lambda app: app.add_api_route("/api{rest:path}", _open_handler, methods=["GET"]),
        "GET /api{rest:path}"),
    "duplicate_of_guarded": (
        _declare_first("/api/config"), "GET /api/config (declared 2 times)"),
    "duplicate_of_listed": (
        _declare_first("/api/apps"), "GET /api/apps (declared 2 times)"),
}


@pytest.mark.parametrize("how", OPEN_ROUTES)
def test_unguarded_route_is_reported(how):
    add, reported = OPEN_ROUTES[how]
    app = main_module.app
    before = list(app.router.routes)
    try:
        add(app)
        result = _completeness(app, UNGUARDED_ALLOWED)
    finally:
        app.router.routes[:] = before
    assert result == ([reported], [])
    assert _completeness(app, UNGUARDED_ALLOWED) == ([], [])


def test_list_naming_a_missing_route_is_reported():
    allowed = {**UNGUARDED_ALLOWED, ("GET", "/api/removed-route"): "no such route"}
    assert _completeness(main_module.app, allowed) == ([], ["GET /api/removed-route"])


def test_each_route_has_the_guard_of_its_group():
    # Not just "some guard": a Superuser route must not slip down to a weaker one.
    expected = {}
    for routes, guard in ((SUPERUSER_ROUTES, main_module.require_superuser_access),
                          (FULL_ROUTES, main_module.require_app_full),
                          (ANY_ROLE_ROUTES, main_module.require_app_access)):
        expected.update({route: [[guard]] for route in routes})
    actual = {route: declared for route, declared in _guards_by_route(main_module.app).items()
              if any(declared)}
    assert actual == expected


# ---------------------------------------------------------------------------
# t32-002 .. t32-005: who reaches which group
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("kind", KINDS)
def test_caller_with_no_role_is_denied_everywhere(platform, kind):
    # t32-002
    headers = platform.caller(kind, roles={})
    assert _wrong_status(platform, ALL_GUARDED, headers, "app_a", _denied) == []
    assert platform.calls() == []


@pytest.mark.parametrize("role", ("webUI-low", "webUI-med", "webUI-full"))
@pytest.mark.parametrize("kind", KINDS)
def test_webui_role_gets_status_only(platform, kind, role):
    # t32-003: a webUI-* role on app_a opens "any role" routes on app_a only.
    headers = platform.caller(kind, roles={"app_a": role})
    assert _wrong_status(platform, FULL_ROUTES, headers, "app_a", _denied) == []
    assert _wrong_status(platform, SUPERUSER_ROUTES, headers, "app_a", _denied) == []
    assert _wrong_status(platform, ANY_ROLE_ROUTES, headers, "app_b", _denied) == []
    assert platform.calls() == []
    assert _not_reached(platform, ANY_ROLE_ROUTES, headers, "app_a") == []


@pytest.mark.parametrize("kind", KINDS)
def test_full_role_manages_its_own_app_only(platform, kind):
    # t32-004
    headers = platform.caller(kind, roles={"app_a": "full"})
    assert _not_reached(platform, FULL_ROUTES, headers, "app_a") == []
    assert _not_reached(platform, ANY_ROLE_ROUTES, headers, "app_a") == []

    platform.reset()
    assert _wrong_status(platform, FULL_ROUTES, headers, "app_b", _denied) == []
    assert _wrong_status(platform, ANY_ROLE_ROUTES, headers, "app_b", _denied) == []
    # DELETE /api/apps/app_a and every other Superuser route.
    assert _wrong_status(platform, SUPERUSER_ROUTES, headers, "app_a", _denied) == []
    assert platform.send(("DELETE", "/api/apps/{app_id}"), headers, "app_a").status_code == 403
    assert platform.calls() == []


@pytest.mark.parametrize("kind", KINDS)
def test_superuser_reaches_every_guarded_route(platform, kind):
    # t32-005
    headers = platform.caller(kind, superuser=True)
    assert _not_reached(platform, ALL_GUARDED, headers, "app_a") == []
    assert _not_reached(platform, {**FULL_ROUTES, **ANY_ROLE_ROUTES}, headers, "app_b") == []


@pytest.mark.parametrize("kind", KINDS)
def test_shadowed_statistics_route_answers_404_to_everyone(platform, kind):
    # GET /api/apps/statistics is matched by GET /api/apps/{app_id}: a plain 404.
    route = ("GET", "/api/apps/statistics")
    for headers in (platform.caller(kind, roles={}), platform.caller(kind, superuser=True)):
        assert platform.send(route, headers).status_code == 404


# ---------------------------------------------------------------------------
# t32-006: listings
# ---------------------------------------------------------------------------

def _from_apps(body):
    return [a["app_id"] for a in body["apps"]], body["total_count"]


def _from_apps_of_type(body):
    return [a["app_id"] for a in body["apps"]], body["count"]


def _from_keys(body):
    data = body["data"]
    return list(data), None


def _from_streamlit(body):
    return list(body), None


def _from_tools(body):
    tools = body["data"]["tools"]
    return [t["app_id"] for t in tools.values()], body["data"]["count"]


LISTINGS = {
    "/api/apps": _from_apps,
    "/api/apps/type/service": _from_apps_of_type,
    "/api/apps/status/running": _from_apps_of_type,
    "/api/services": _from_keys,
    "/api/health": _from_keys,
    "/api/streamlit/running": _from_streamlit,
    "/api/mcp/tools": _from_tools,
}


def _listed(platform, path, headers):
    response = platform.send(("GET", path), headers)
    assert response.status_code == 200, f"{path} -> {response.status_code}"
    ids, count = LISTINGS[path](response.json())
    if count is not None:
        assert count == len(ids), f"{path}: count {count} for {len(ids)} entries"
    return ids


@pytest.mark.parametrize("path", LISTINGS)
@pytest.mark.parametrize("kind", KINDS)
def test_listing_shows_only_apps_with_a_role(platform, kind, path):
    headers = platform.caller(kind, roles={"app_a": "webUI-low"})
    assert _listed(platform, path, headers) == ["app_a-id"]


@pytest.mark.parametrize("path", LISTINGS)
@pytest.mark.parametrize("kind", KINDS)
def test_listing_for_caller_without_roles_is_empty(platform, kind, path):
    headers = platform.caller(kind, roles={})
    assert _listed(platform, path, headers) == []


@pytest.mark.parametrize("path", LISTINGS)
@pytest.mark.parametrize("kind", KINDS)
def test_listing_for_superuser_has_every_app(platform, kind, path):
    headers = platform.caller(kind, superuser=True)
    listed = _listed(platform, path, headers)
    assert {"app_a-id", "app_b-id"} <= set(listed)
    # An entry whose App is no longer registered is for a superuser only.
    keyed_by_manager = path in ("/api/services", "/api/health", "/api/streamlit/running",
                                "/api/mcp/tools")
    assert (STALE_ID in listed) == keyed_by_manager


@pytest.mark.parametrize("path", LISTINGS)
@pytest.mark.parametrize("kind", KINDS)
def test_listing_drops_entry_of_unregistered_app(platform, kind, path):
    headers = platform.caller(kind, roles={"app_a": "full", "app_b": "full", "gone": "full"})
    assert sorted(_listed(platform, path, headers)) == ["app_a-id", "app_b-id"]


@pytest.mark.parametrize("path", LISTINGS)
@pytest.mark.parametrize("kind, queries", [("session", 1), ("token", 0)])
def test_listing_reads_roles_at_most_once(platform, monkeypatch, kind, queries, path):
    # Each RoleStore query opens a Postgres connection: one for a session
    # whatever the number of Apps, none for a token (its claims carry the roles).
    roles = {"app_a": "full", "app_b": "full"}
    headers = platform.caller(kind, roles=roles)
    one_app, all_apps = MagicMock(return_value="full"), MagicMock(return_value=roles)
    monkeypatch.setattr(main_module.role_store, "get_role", one_app)
    monkeypatch.setattr(main_module.role_store, "get_all_roles", all_apps)
    assert sorted(_listed(platform, path, headers)) == ["app_a-id", "app_b-id"]
    assert one_app.call_count + all_apps.call_count == queries


def test_listing_without_identity_after_the_gate_is_401(platform, monkeypatch):
    # The session vanishes between the middleware and the handler: fail closed.
    request = SimpleNamespace(state=SimpleNamespace(jwt_claims=None))
    monkeypatch.setattr(main_module, "_session_user", lambda r: None)
    with pytest.raises(HTTPException) as exc:
        main_module._visible_app_ids(request)
    assert exc.value.status_code == 401


# ---------------------------------------------------------------------------
# t32-007: unknown App, no identity
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("kind", KINDS)
def test_unknown_app_is_404_on_app_routes(platform, kind):
    app_routes = {**FULL_ROUTES, **ANY_ROLE_ROUTES}
    for headers in (platform.caller(kind, roles={}), platform.caller(kind, superuser=True),
                    platform.caller(kind, roles={"app_a": "full"})):
        wrong = _wrong_status(platform, app_routes, headers, "missing-id", lambda route: 404)
        assert wrong == []
    assert platform.calls() == []


# ---------------------------------------------------------------------------
# T-0033: a user who is not active has no session
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("superuser, route", [
    (False, ("GET", "/api/apps")),
    (True, ("GET", "/api/apps")),
    (True, ("GET", "/api/system/metrics")),   # Superuser-only
])
def test_inactive_user_has_no_session(platform, superuser, route):
    # The session row is still valid (it passes the middleware gate); only
    # `users.is_active` is false, however it got there. No role, not even a
    # Superuser's, is read from that session.
    headers = platform.caller("session", superuser=superuser, roles={"app_a": "full"})
    platform.user["is_active"] = False
    response = platform.send(route, headers)
    assert response.status_code in (401, 403)
    assert "app_a" not in response.text
    assert platform.calls() == []

    platform.user["is_active"] = True
    assert platform.send(route, headers).status_code == 200


def test_no_session_and_no_token_is_401_everywhere(platform):
    routes = [*ALL_GUARDED, *(("GET", path) for path in LISTINGS)]
    wrong = _wrong_status(platform, routes, {}, "app_a", lambda route: 401)
    assert wrong == []
    assert platform.calls() == []
