"""t34-002 (example_tools_callable, docs/Tasks/T-0034.md): a real MCP client over SSE calls the
tools of examples/mcp_server_example.py, served by uvicorn on a free loopback port.

Usage: ENV=dev python tests/cache/t34_check.py
  EXAMPLE  example file under test (default: the one in this checkout). Point it at a pre-T-0034
           copy as a negative control: the check must FAIL there.
Exit 0 = PASS, 1 = FAIL, 2 = refused.
"""
import asyncio
import importlib.util
import os
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

if os.environ.get("ENV", "dev") != "dev":
    print(f"ENV={os.environ['ENV']} refused (dev only)", file=sys.stderr)
    sys.exit(2)

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from regression_core import Server  # noqa: E402

EXAMPLE = Path(os.environ.get("EXAMPLE") or HERE.parents[1] / "examples/mcp_server_example.py").resolve()
oks = []


def check(ok, msg):
    print(f"  {'ok  ' if ok else 'FAIL'} {msg}")
    oks.append(bool(ok))


def texts(r):
    return [(c.type, getattr(c, "text", None)) for c in r.content]


async def session(url):
    from mcp import ClientSession
    from mcp.client.sse import sse_client
    async with sse_client(url) as (r, w), ClientSession(r, w) as c:
        await c.initialize()
        # No list_tools first: the calls must work for a client that goes straight to call_tool.
        r = await c.call_tool("echo", {"message": "hola"})
        check(r.isError is False and texts(r) == [("text", "Echo: hola")],
              f"echo hola -> isError={r.isError} {texts(r)}")

        before = datetime.now()
        r = await c.call_tool("get_time", {})
        after = datetime.now()
        try:
            t = datetime.fromisoformat(texts(r)[0][1])
            near = before - timedelta(seconds=1) <= t <= after + timedelta(seconds=1)
        except (ValueError, TypeError, IndexError):
            near = False
        check(r.isError is False and len(r.content) == 1 and near,
              f"get_time -> isError={r.isError} {texts(r)} (ISO-8601, current time)")

        r = await c.call_tool("no_such_tool", {})
        check(r.isError is True, f"unknown tool -> isError={r.isError} {texts(r)}")

        r = await c.call_tool("echo", {"message": "again"})
        check(r.isError is False and texts(r) == [("text", "Echo: again")],
              f"same session after the error: echo -> isError={r.isError} {texts(r)}")
        names = [t.name for t in (await c.list_tools()).tools]
        check(names == ["get_time", "echo"], f"same session after the error: list_tools -> {names}")


def main():
    print(f"  example: {EXAMPLE}")
    spec = importlib.util.spec_from_file_location("mcp_server_example", EXAMPLE)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    with Server(m._build_mcp_app()) as s:
        try:
            asyncio.run(asyncio.wait_for(session(s.url), 30))
        except BaseException as e:  # anyio wraps client errors in an ExceptionGroup
            check(False, f"session broke: {e!r}")
        time.sleep(0.3)
        bad = [l for _, l in s.logs.lines if re.search(r"TypeError|\b500\b", l)]
        check(s.logs.lines and not bad, f"server log: {len(s.logs.lines)} lines, TypeError/500: {bad}")
    ok = all(oks)
    print(f"{'PASS' if ok else 'FAIL'} t34-002 example_tools_callable")
    sys.stdout.flush()
    os._exit(0 if ok else 1)


if __name__ == "__main__":
    main()
