"""T-0036 acceptance checks (docs/Tasks/T-0036.md), independent of tests/unit/test_streamlit_launch.py.

Nothing in the manager is patched: the real `StreamlitManager`, `PortManager` and `AppRegistry` on a
real `ConfigManager` (temp config.json, one-port range, logs in a temp dir), and the real
`subprocess.Popen`. The Streamlit process is faked one level lower: a `python3` shim first on PATH
checks the manager's command line (`python3 -m streamlit run <main_file> --server.port <port> ...`)
and `exec`s the real interpreter on the App's own main.py with the port, so the pid the manager
tracks IS the fake App. The App's main.py says what it does (bind after N s, never bind, exit 1).

Route checks (003 route, 006) run latarnia.main's ASGI app under a real uvicorn server on a free
loopback port (lifespan off) and talk real HTTP from threads; the caller is a superuser Machine
Token (token_store.authorize patched), app_manager / streamlit_manager are the instances above,
health_monitor.get_overall_status is stubbed (it would look the App up in another registry).

Negative control: `x06` runs 006 with asyncio.to_thread replaced by a direct call (the route as it
was before T-0036); 006's checks must FAIL there (exit 1 is the expected result of x06).

Usage: ENV=dev PYTHONPATH=src python tests/cache/t36_check.py <001|002|003|004|005|006|x06>
Exit 0 = PASS, 1 = FAIL, 2 = refused/usage.
"""
import asyncio
import json
import logging
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

if os.environ.get("ENV", "dev") != "dev":
    print(f"ENV={os.environ['ENV']} refused (dev only)", file=sys.stderr)
    sys.exit(2)
os.environ["ENV"] = "dev"

APP_ID = "t36chk"
OK = True


def check(ok, msg):
    global OK
    print(f"  {'ok  ' if ok else 'FAIL'} {msg}")
    OK = OK and bool(ok)
    return bool(ok)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def connects(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def bindable(port):
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


APP_BIND_AFTER = """import socket, sys, time
time.sleep({delay})
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", int(sys.argv[1]))); s.listen()
time.sleep(600)
"""
APP_NEVER_BINDS = "import time\ntime.sleep(600)\n"
APP_EXITS_1 = "import sys\nsys.exit(1)\n"


class Capture(logging.Handler):
    def __init__(self):
        super().__init__(0)
        self.records = []

    def emit(self, r):
        self.records.append(r)

    def errors(self):
        return [r for r in self.records if r.levelno >= logging.ERROR]


class Env:
    """Temp env root: config.json, logs, one App, a python3 shim on PATH."""

    def __init__(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t36chk_"))
        self.port = free_port()
        for d in ("config", "data", "logs", "bin", "app"):
            (self.tmp / d).mkdir()
        cfg = {"process_manager": {"data_dir": str(self.tmp / "data"), "logs_dir": str(self.tmp / "logs"),
                                   "port_range": {"start": self.port, "end": self.port}},
               "redis": {"db": 15}}
        (self.tmp / "config" / "config.json").write_text(json.dumps(cfg))
        shim = self.tmp / "bin" / "python3"
        shim.write_text(
            "#!/bin/sh\n"
            '[ "$1 $2 $3 $5" = "-m streamlit run --server.port" ] || { echo "t36 shim: unexpected cmd: $*" >&2; exit 3; }\n'
            f'exec "{sys.executable}" "$4" "$6"\n')
        shim.chmod(0o755)
        os.environ["PATH"] = f"{self.tmp / 'bin'}{os.pathsep}{os.environ['PATH']}"

        from latarnia.core.config import ConfigManager
        from latarnia.managers.app_manager import (
            AppManifest, AppRegistry, AppRegistryEntry, AppStatus, AppType)
        from latarnia.managers.port_manager import PortManager
        from latarnia.managers.streamlit_manager import StreamlitManager
        from types import SimpleNamespace
        self.AppStatus = AppStatus
        self.cm = ConfigManager(self.tmp / "config" / "config.json")
        assert self.cm.config.process_manager.port_range.start == self.port
        self.registry = AppRegistry(self.cm)
        self.registry.register_app(AppRegistryEntry(
            app_id=APP_ID, name=APP_ID, type=AppType.STREAMLIT, description="t36", version="1.0.0",
            status=AppStatus.READY, path=self.tmp / "app",
            manifest=AppManifest(name=APP_ID, type="streamlit", description="t36", version="1.0.0",
                                 author="t36", main_file="main.py")))
        self.app_manager = SimpleNamespace(registry=self.registry)
        self.pm = PortManager(self.cm)
        self.sm = StreamlitManager(self.cm, self.app_manager, self.pm)
        # latarnia.main (imported later, for the route checks) builds its own managers from
        # ./config/config.json at import: point it at this env root, not /opt/latarnia.
        os.chdir(self.tmp)

    def app(self, source):
        (self.tmp / "app" / "main.py").write_text(source)

    def status(self):
        s = self.registry.get_app(APP_ID).status
        return s.value if hasattr(s, "value") else s

    def own_processes(self):
        import psutil
        out = []
        for p in psutil.process_iter(["pid", "cmdline"]):
            try:
                if any(str(self.tmp) in (a or "") for a in (p.info["cmdline"] or [])):
                    out.append(p)
            except psutil.Error:
                pass
        return out

    def close(self):
        import psutil
        try:
            self.sm.stop_all()
        except Exception as e:
            print(f"  note: stop_all: {e!r}")
        left = self.own_processes()
        check(not left, f"no process of this check left running ({[p.pid for p in left]})")
        for p in left:
            p.kill()
        psutil.wait_procs(left, timeout=5)
        os.chdir("/")
        shutil.rmtree(self.tmp, ignore_errors=True)


def launch_timed(env):
    t0 = time.monotonic()
    r = env.sm.launch_streamlit_app(APP_ID)
    return r, time.monotonic() - t0


def assert_cleaned_up(env, cap, pid):
    import psutil
    try:
        state = psutil.Process(pid).status()  # a zombie still counts as not cleaned up
    except psutil.NoSuchProcess:
        state = None
    check(state is None, f"process {pid} no longer exists (state: {state or 'gone'})")
    check(env.pm.get_app_port(APP_ID) is None and not env.pm.allocations,
          f"port manager: no allocation left (app_port={env.pm.get_app_port(APP_ID)}, allocations={list(env.pm.allocations)})")
    check(bindable(env.port), f"port {env.port} free on the machine (bindable)")
    check(APP_ID not in env.sm.processes, "App not in StreamlitManager.processes")
    check(env.status() != "running", f"App Registry status not running (is {env.status()!r})")
    ri = env.registry.get_app(APP_ID).runtime_info
    check(ri.process_id is None and ri.assigned_port is None,
          f"runtime_info cleared (pid={ri.process_id}, port={ri.assigned_port})")
    errs = cap.errors()
    for r in errs:
        print(f"    ERROR line [{r.name}]: {r.getMessage()}")
    check(len(errs) == 1, f"exactly one ERROR line (got {len(errs)})")
    if errs:
        m = errs[0].getMessage()
        check(APP_ID in m and f"{APP_ID}-streamlit.log" in m, "the ERROR names the App and its -streamlit.log file")


def with_capture(fn):
    cap = Capture()
    root = logging.getLogger()
    old = root.level
    root.setLevel(logging.DEBUG)
    root.addHandler(cap)
    try:
        return fn(), cap
    finally:
        root.removeHandler(cap)
        root.setLevel(old)


def find_pid_of(env):
    """pid of the fake App process (the shim execs, so it is the Popen pid)."""
    procs = [p for p in env.own_processes() if any(a.endswith("main.py") for a in p.cmdline())]
    return [p.pid for p in procs]


# -- platform under uvicorn -------------------------------------------------------------------
class Platform:
    def __init__(self, env):
        import uvicorn
        from latarnia import main
        self.main = main
        self.patches = [
            patch.object(main, "app_manager", env.app_manager),
            patch.object(main, "streamlit_manager", env.sm),
            patch.object(main.health_monitor, "get_overall_status",
                         lambda app_id: {"overall_status": "green", "detail": None}),
            patch.object(main.token_store, "authorize",
                         lambda raw: {"sub": "u-t36", "super": True, "apps": {}} if raw == "t36tok" else None),
        ]
        for p in self.patches:
            p.start()
        self.port = free_port()
        self.server = uvicorn.Server(uvicorn.Config(main.app, host="127.0.0.1", port=self.port,
                                                    lifespan="off", log_level="warning"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        for _ in range(100):
            if self.server.started:
                break
            time.sleep(0.05)
        assert self.server.started, "uvicorn did not start"
        self.base = f"http://127.0.0.1:{self.port}"
        self.headers = {"Authorization": "Bearer t36tok"}

    def request(self, method, path):
        import httpx
        return httpx.request(method, self.base + path, headers=self.headers, timeout=60)

    def close(self):
        self.server.should_exit = True
        self.thread.join(10)
        for p in self.patches:
            p.stop()


# -- checks -------------------------------------------------------------------------------------
def c001(env):
    print("t36-001 waits_for_port")
    env.app(APP_BIND_AFTER.format(delay=3))
    seen = {}

    def sample():
        time.sleep(1.5)
        seen["status"] = env.status()
        seen["pids"] = find_pid_of(env)
    th = threading.Thread(target=sample)
    th.start()
    r, dt = launch_timed(env)
    up = connects(r["port"]) if r else False
    th.join()
    print(f"    returned after {dt:.2f}s: {r}")
    check(r is not None, "launch returned a result")
    if not r:
        return
    check(dt >= 3, f"returned after >= 3 s ({dt:.2f}s)")
    check(dt < 4.5, f"returned soon after the port bound (< 4.5 s, {dt:.2f}s)")
    check(up, f"TCP connect to returned port {r['port']} succeeds right after the return")
    check(r["status"] == "running", "result status == running")
    check(r["port"] == env.port and r["url"].endswith(f":{env.port}"), f"url {r['url']!r} ends in :{env.port}")
    check(env.status() == "running", f"App Registry shows running ({env.status()!r})")
    check(seen.get("status") != "running", f"App Registry NOT running while waiting at 1.5 s ({seen.get('status')!r})")
    check(seen.get("pids") == [r["pid"]], f"the tracked pid is the fake App process ({seen.get('pids')} vs {r['pid']})")


def c002(env):
    print("t36-002 fast_app_not_delayed")
    env.app(APP_BIND_AFTER.format(delay=0))
    r, dt = launch_timed(env)
    print(f"    returned after {dt:.2f}s")
    check(r is not None and r["status"] == "running", "launch returned running")
    check(dt < 1.5, f"returned in < 1.5 s ({dt:.2f}s)")


def _failing(env, source, limit, lower=0.0):
    from latarnia.managers import streamlit_manager as smod
    env.app(source)
    with patch.object(smod, "STARTUP_TIMEOUT_SECONDS", 2):
        pids = []

        def run():
            # record the pid the manager started, before it is cleaned up
            orig = env.sm._wait_for_port

            def spy(process, port):
                pids.append(process.pid)
                return orig(process, port)
            with patch.object(env.sm, "_wait_for_port", spy):
                return launch_timed(env)
        (r, dt), cap = with_capture(run)
    print(f"    returned after {dt:.2f}s: {r}")
    check(r is None, "launch returned None")
    check(lower <= dt < limit, f"returned in [{lower}, {limit}) s ({dt:.2f}s)")
    check(len(pids) == 1, f"one process started ({pids})")
    if pids:
        assert_cleaned_up(env, cap, pids[0])


def c003(env):
    print("t36-003 never_listens (STARTUP_TIMEOUT_SECONDS=2)")
    _failing(env, APP_NEVER_BINDS, 4, lower=2)
    print("  route: POST /api/apps/{id}/streamlit/launch, same situation (real uvicorn)")
    from latarnia.managers import streamlit_manager as smod
    plat = Platform(env)
    try:
        with patch.object(smod, "STARTUP_TIMEOUT_SECONDS", 2):
            t0 = time.monotonic()
            resp = plat.request("POST", f"/api/apps/{APP_ID}/streamlit/launch")
            dt = time.monotonic() - t0
    finally:
        plat.close()
    print(f"    HTTP {resp.status_code} {resp.text[:120]} after {dt:.2f}s")
    check(resp.status_code == 500, "status 500")
    check(resp.json().get("detail") == "Failed to launch Streamlit app", "detail 'Failed to launch Streamlit app'")
    check(not find_pid_of(env), "no fake App process left after the route answered")
    check(APP_ID not in env.sm.processes and bindable(env.port), "App not tracked, port free")


def c004(env):
    print("t36-004 exits_early (exit code 1)")
    _failing(env, APP_EXITS_1, 1.5)


def c005(env):
    print("t36-005 already_running")
    env.app(APP_BIND_AFTER.format(delay=0))
    first, _ = launch_timed(env)
    check(first is not None, "first launch running")
    if not first:
        return
    second, dt = launch_timed(env)
    print(f"    first {first}  second {second} after {dt:.3f}s")
    check(dt < 0.5, f"second launch returned in < 0.5 s ({dt:.3f}s)")
    check(second and second["port"] == first["port"] and second["pid"] == first["pid"], "same port and pid")
    pids = find_pid_of(env)
    check(pids == [first["pid"]], f"exactly one App process ({pids})")


def c006(env, control=False):
    print("t36-006 event_loop_free" + (" -- NEGATIVE CONTROL: to_thread replaced by a direct call" if control else ""))
    env.app(APP_BIND_AFTER.format(delay=3))
    ctx = None
    if control:
        async def direct(fn, *a, **kw):
            return fn(*a, **kw)
        ctx = patch.object(asyncio, "to_thread", direct)
        ctx.start()
    plat = Platform(env)
    out = {}
    try:
        def do_launch():
            t0 = time.monotonic()
            out["launch"] = plat.request("POST", f"/api/apps/{APP_ID}/streamlit/launch")
            out["launch_end"] = time.monotonic()
            out["launch_dt"] = out["launch_end"] - t0
        th = threading.Thread(target=do_launch)
        th.start()
        time.sleep(0.5)
        t0 = time.monotonic()
        listing = plat.request("GET", "/api/apps")
        t1 = time.monotonic()
        pending_when_answered = "launch" not in out
        th.join(60)
    finally:
        plat.close()
        if ctx:
            ctx.stop()
    ldt = t1 - t0
    print(f"    GET /api/apps -> {listing.status_code} in {ldt:.3f}s; launch -> "
          f"{out['launch'].status_code} after {out['launch_dt']:.2f}s")
    check(listing.status_code == 200 and listing.json().get("total_count") == 1, "GET /api/apps answered 200 with the App")
    check(ldt < 0.5, f"GET /api/apps answered in < 0.5 s ({ldt:.3f}s)")
    check(pending_when_answered and t1 < out["launch_end"], "answered before the launch returned")
    check(out["launch"].status_code == 200 and out["launch"].json().get("status") == "running", "launch 200 running")
    check(out["launch_dt"] >= 3, f"launch took >= 3 s ({out['launch_dt']:.2f}s)")


CHECKS = {"001": c001, "002": c002, "003": c003, "004": c004, "005": c005, "006": c006,
          "x06": lambda e: c006(e, control=True)}

if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in CHECKS:
        print(__doc__)
        sys.exit(2)
    env = Env()
    try:
        CHECKS[sys.argv[1]](env)
    except Exception as e:
        import traceback
        traceback.print_exc()
        check(False, f"exception: {e!r}")
    finally:
        env.close()
    print(f"{'PASS' if OK else 'FAIL'} t36-{sys.argv[1]}")
    sys.exit(0 if OK else 1)
