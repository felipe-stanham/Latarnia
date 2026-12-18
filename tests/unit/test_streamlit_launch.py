"""T-0036: a Streamlit App launch returns only once the App's port answers.

The Streamlit process is replaced by a small Python script (`subprocess.Popen`
is wrapped so the manager's command line is swapped for the script); everything
else is real: the `StreamlitManager`, a `PortManager` limited to one free port,
and an in-memory App Registry. The route tests go through the platform's ASGI
app with the managers the launch route uses replaced and the caller a Machine
Token with `super`.

  t36-001 .. t36-005: the manager.      t36-006: the route and the event loop.
"""
import asyncio
import logging
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import httpx
import psutil
import pytest
from fastapi.testclient import TestClient

from latarnia import main as main_module
from latarnia.core.config import ConfigManager
from latarnia.managers import streamlit_manager as streamlit_module
from latarnia.managers.app_manager import (
    AppManifest, AppRegistry, AppRegistryEntry, AppStatus, AppType)
from latarnia.managers.port_manager import PortManager
from latarnia.managers.streamlit_manager import StreamlitManager

APP_ID = "t36-app"

# The fake Streamlit process: binds the port it is given after a delay, then
# listens until it is stopped.
LISTEN_AFTER = """
import socket, sys, time
port, delay = int(sys.argv[1]), float(sys.argv[2])
time.sleep(delay)
server = socket.socket()
server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
server.bind(("127.0.0.1", port))
server.listen()
time.sleep(600)
"""
NEVER_LISTENS = "import time\ntime.sleep(600)\n"
EXITS_AT_ONCE = "import sys\nsys.exit(1)\n"


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Launch:
    """A real StreamlitManager around one registered Streamlit App."""

    def __init__(self, monkeypatch, tmp_path):
        self.tmp_path = tmp_path
        logs = tmp_path / "logs"
        logs.mkdir()
        app_dir = tmp_path / "app"
        app_dir.mkdir()
        (app_dir / "main.py").write_text("")

        self.port = _free_port()
        config = Mock()
        config.process_manager.port_range.start = self.port
        config.process_manager.port_range.end = self.port
        config.process_manager.mcp_port_range.start = 9001
        config.process_manager.mcp_port_range.end = 9001
        config_manager = Mock(spec=ConfigManager)
        config_manager.config = config
        config_manager.get_logs_dir.return_value = logs

        self.registry = AppRegistry(config_manager)
        self.registry.register_app(AppRegistryEntry(
            app_id=APP_ID, name="t36app", type=AppType.STREAMLIT, description="t36",
            version="1.0.0", status=AppStatus.READY, path=app_dir,
            manifest=AppManifest(
                name="t36app", type="streamlit", description="t36", version="1.0.0",
                author="t36", main_file="main.py")))
        self.app_manager = SimpleNamespace(registry=self.registry)
        self.port_manager = PortManager(config_manager)
        self.manager = StreamlitManager(config_manager, self.app_manager, self.port_manager)

        # What the fake process runs, and what was started.
        self.script = tmp_path / "fake_streamlit.py"
        self.delay = 0.0
        self.procs = []
        real_popen = subprocess.Popen

        def fake_popen(cmd, **kwargs):
            port = cmd[cmd.index("--server.port") + 1]
            proc = real_popen(
                [sys.executable, str(self.script), port, str(self.delay)], **kwargs)
            self.procs.append(proc)
            return proc

        monkeypatch.setattr(subprocess, "Popen", fake_popen)

    def fake_process(self, source, delay=0.0):
        self.script.write_text(source)
        self.delay = delay

    @property
    def entry(self):
        return self.registry.get_app(APP_ID)

    def stop(self):
        self.manager.stop_all()
        for proc in self.procs:
            proc.kill()
            proc.wait()


@pytest.fixture
def launch(monkeypatch, tmp_path):
    env = Launch(monkeypatch, tmp_path)
    yield env
    env.stop()


def _connects(port):
    with socket.create_connection(("127.0.0.1", port), timeout=1):
        return True


def _error_lines(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]


def _assert_cleaned_up(launch, caplog, pid):
    assert not psutil.pid_exists(pid)
    assert launch.port_manager.get_app_port(APP_ID) is None
    assert launch.port not in launch.port_manager.allocations
    assert APP_ID not in launch.manager.processes
    assert launch.entry.status != AppStatus.RUNNING
    assert launch.entry.runtime_info.process_id is None
    assert launch.entry.runtime_info.assigned_port is None
    errors = _error_lines(caplog)
    assert len(errors) == 1
    assert APP_ID in errors[0]
    assert f"{APP_ID}-streamlit.log" in errors[0]


# ---------------------------------------------------------------------------
# t36-001 .. t36-005: the manager
# ---------------------------------------------------------------------------

def test_t36_001_waits_for_port(launch):
    launch.fake_process(LISTEN_AFTER, delay=3)
    started = time.monotonic()
    result = launch.manager.launch_streamlit_app(APP_ID)
    elapsed = time.monotonic() - started

    assert elapsed >= 3
    assert result is not None
    assert _connects(result["port"])
    assert result["status"] == "running"
    assert result["url"].endswith(f":{launch.port}")
    assert result["port"] == launch.port
    assert launch.entry.status == AppStatus.RUNNING
    assert launch.entry.runtime_info.assigned_port == launch.port
    assert launch.entry.runtime_info.process_id == str(result["pid"])


def test_t36_001_registry_running_only_once_port_answers(launch):
    launch.fake_process(LISTEN_AFTER, delay=3)
    outcome = {}
    worker = threading.Thread(
        target=lambda: outcome.update(result=launch.manager.launch_streamlit_app(APP_ID)))
    worker.start()
    time.sleep(1)
    assert worker.is_alive()
    status_while_waiting = launch.entry.status
    worker.join()

    assert status_while_waiting != AppStatus.RUNNING
    assert outcome["result"] is not None
    assert launch.entry.status == AppStatus.RUNNING


def test_t36_002_fast_app_not_delayed(launch):
    launch.fake_process(LISTEN_AFTER, delay=0)
    started = time.monotonic()
    result = launch.manager.launch_streamlit_app(APP_ID)
    elapsed = time.monotonic() - started

    assert result is not None
    assert elapsed < 1.5


def test_t36_003_never_listens(launch, monkeypatch, caplog):
    monkeypatch.setattr(streamlit_module, "STARTUP_TIMEOUT_SECONDS", 2)
    launch.fake_process(NEVER_LISTENS)
    caplog.set_level(logging.DEBUG)
    started = time.monotonic()
    result = launch.manager.launch_streamlit_app(APP_ID)
    elapsed = time.monotonic() - started

    assert result is None
    assert 2 <= elapsed < 4
    assert len(launch.procs) == 1
    _assert_cleaned_up(launch, caplog, launch.procs[0].pid)


def test_t36_003_route_answers_500(launch, monkeypatch):
    monkeypatch.setattr(streamlit_module, "STARTUP_TIMEOUT_SECONDS", 2)
    launch.fake_process(NEVER_LISTENS)
    headers = _platform(monkeypatch, launch)

    response = TestClient(main_module.app, raise_server_exceptions=False).post(
        f"/api/apps/{APP_ID}/streamlit/launch", headers=headers)

    assert response.status_code == 500
    assert response.json()["detail"] == "Failed to launch Streamlit app"
    assert not psutil.pid_exists(launch.procs[0].pid)


def test_t36_004_exits_early(launch, caplog):
    launch.fake_process(EXITS_AT_ONCE)
    caplog.set_level(logging.DEBUG)
    started = time.monotonic()
    result = launch.manager.launch_streamlit_app(APP_ID)
    elapsed = time.monotonic() - started

    assert result is None
    assert elapsed < 1.5
    assert len(launch.procs) == 1
    _assert_cleaned_up(launch, caplog, launch.procs[0].pid)


def test_t36_005_already_running(launch):
    launch.fake_process(LISTEN_AFTER, delay=0)
    first = launch.manager.launch_streamlit_app(APP_ID)
    assert first is not None

    started = time.monotonic()
    second = launch.manager.launch_streamlit_app(APP_ID)
    elapsed = time.monotonic() - started

    assert elapsed < 0.5
    assert second["port"] == first["port"]
    assert second["pid"] == first["pid"]
    assert len(launch.procs) == 1


# ---------------------------------------------------------------------------
# t36-006: the launch does not block the event loop
# ---------------------------------------------------------------------------

def _platform(monkeypatch, launch):
    """Put the launch's manager and registry behind the platform's ASGI app and
    return the headers of a Machine Token with `super`."""
    m = main_module
    health_monitor = MagicMock()
    health_monitor.get_overall_status.return_value = {"overall_status": "green", "detail": None}
    monkeypatch.setattr(m, "app_manager", launch.app_manager)
    monkeypatch.setattr(m, "streamlit_manager", launch.manager)
    monkeypatch.setattr(m, "health_monitor", health_monitor)
    claims = {"sub": "u-token", "super": True, "apps": {}}
    monkeypatch.setattr(m.token_store, "authorize", lambda raw: claims if raw == "tok" else None)
    return {"Authorization": "Bearer tok"}


def test_t36_006_event_loop_free(launch, monkeypatch):
    launch.fake_process(LISTEN_AFTER, delay=3)
    headers = _platform(monkeypatch, launch)

    async def scenario():
        transport = httpx.ASGITransport(app=main_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://platform") as client:
            started = time.monotonic()
            pending = asyncio.create_task(
                client.post(f"/api/apps/{APP_ID}/streamlit/launch", headers=headers))
            await asyncio.sleep(0.5)  # the launch request is under way

            asked = time.monotonic()
            listing = await client.get("/api/apps", headers=headers)
            listing_seconds = time.monotonic() - asked
            launch_done_when_listed = pending.done()

            launched = await pending
            return (listing, listing_seconds, launch_done_when_listed,
                    launched, time.monotonic() - started)

    listing, listing_seconds, launch_done_when_listed, launched, launch_seconds = asyncio.run(
        scenario())

    assert listing.status_code == 200
    assert listing_seconds < 0.5
    assert not launch_done_when_listed
    assert launched.status_code == 200
    assert launched.json()["status"] == "running"
    assert launch_seconds >= 3
