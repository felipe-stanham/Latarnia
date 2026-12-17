"""
T-0035: the audit line of a login attempt reaches the console and
`latarnia-main.log` of a platform that runs with `logging.level=WARNING`, as prd does.

`latarnia.main` runs under uvicorn in a child process, with its real lifespan and
`setup_logging()`, in a temp directory with its own `config/config.json` (so no App,
log or data file of the checkout is touched). The same way `tests/cache/t31_check.py`
(`serve`, `Server`, `x01`) runs it.

Skipped automatically when Postgres or Redis is unreachable.
"""
import base64
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from latarnia.core.config import ConfigManager
from latarnia.core.pg_client import PgClient

SRC = Path(__file__).resolve().parents[2] / "src"
TEST_DB = "latarnia_platform_test_audit_level"
CLIENT_IP = "203.0.113.9"

# The child: latarnia.main under uvicorn, pointed at the scratch DB and away from a
# running Caddy.
SERVE = """
import sys
import uvicorn
import latarnia.main as main
main.auth_db.db_name = sys.argv[2]
main.caddy_manager.admin_url = "http://127.0.0.1:1"
main.caddy_manager.main_caddyfile = "/nonexistent/Caddyfile"
uvicorn.run(main.app, host="127.0.0.1", port=int(sys.argv[1]), log_level="info")
"""


def _reachable(host, port):
    try:
        with socket.create_connection((host, port), timeout=1):
            return True
    except OSError:
        return False


@pytest.fixture
def platform(tmp_path):
    """The platform under uvicorn at `logging.level=WARNING`. Yields (client, tmp dir,
    console file); the console file is the child's stdout and stderr."""
    cfg = ConfigManager()
    cfg.load_config()
    pg = PgClient(cfg)
    if not pg.check_connectivity():
        pytest.skip("Postgres not reachable")
    if not _reachable(cfg.config.redis.host, cfg.config.redis.port):
        # The lifespan would otherwise try to start Redis on this machine.
        pytest.skip("Redis not reachable")
    if pg.database_exists(TEST_DB):
        pg.drop_database(TEST_DB)

    (tmp_path / "config").mkdir()
    (tmp_path / "data").mkdir()
    (tmp_path / "logs").mkdir()
    # The child reads only this file, so it carries the parent's Redis and Postgres.
    (tmp_path / "config" / "config.json").write_text(json.dumps({
        "process_manager": {"data_dir": str(tmp_path / "data"),
                            "logs_dir": str(tmp_path / "logs")},
        "redis": {"host": cfg.config.redis.host, "port": cfg.config.redis.port,
                  "db": 15},
        "postgres": cfg.config.postgres.model_dump(),
        "logging": {"level": "WARNING"},
    }))
    env = {
        **os.environ,
        "PYTHONPATH": str(SRC),
        "ENV": "dev",
        "LATARNIA_JWT_SECRET": "t35-jwt-secret-0123456789-abcdef",
        "LATARNIA_TOTP_ENC_KEY": base64.b64encode(b"t35-totp-key-0123456789abcdefghi").decode(),
    }
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    console = tmp_path / "console.out"
    out = open(console, "w+")
    client = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=15)
    proc = None
    try:
        proc = subprocess.Popen([sys.executable, "-c", SERVE, str(port), TEST_DB],
                                cwd=tmp_path, env=env, stdout=out, stderr=out)
        for _ in range(150):
            assert proc.poll() is None, "server exited: " + console.read_text()[-1500:]
            try:
                client.get("/auth/login")
                break
            except httpx.TransportError:
                time.sleep(0.2)
        else:
            raise AssertionError("server did not start: " + console.read_text()[-1500:])
        yield client, tmp_path, console
    finally:
        client.close()
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(20)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        out.close()
        # config.json holds the Postgres settings, superuser_password included; pytest
        # keeps recent tmp dirs, so the file must not outlive the test.
        (tmp_path / "config" / "config.json").unlink(missing_ok=True)
        if pg.database_exists(TEST_DB):
            pg.drop_database(TEST_DB)


def test_audit_line_in_console_and_log_file_at_root_warning(platform):  # t35-006
    client, tmp_path, console = platform
    r = client.post("/auth/login", data={"username": "nobody", "code": "000000"},
                    headers={"X-Forwarded-For": CLIENT_IP})
    assert r.status_code == 401
    want = (f"auth_event=login result=failed reason=unknown_user user=nobody "
            f"ip={CLIENT_IP}")
    texts = {"console": console.read_text(),
             "latarnia-main.log": (tmp_path / "logs" / "latarnia-main.log").read_text()}
    for name, text in texts.items():
        assert text.count(want) == 1, f"{name}: {text[-1500:]}"
        assert len(re.findall(r"auth_event=", text)) == 1, name
        # The platform really runs at WARNING: its own startup INFO lines are absent.
        assert "Starting Latarnia main application" not in text, name
    # The line carries the level of the record, INFO, in the configured format.
    log_line = next(l for l in texts["latarnia-main.log"].splitlines() if want in l)
    assert "INFO" in log_line and "[latarnia.auth.audit]" in log_line
