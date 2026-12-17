"""T-0033 test App (tests/cache/t33_platform.py copies it into a temp apps/ dir).

A real Service App started by the real platform (SubprocessLauncher, macOS): REST on
--port, MCP server on --mcp-port, Redis Streams on --redis-url. Everything it shows comes
from `t33_data.json` next to it, written by the harness: the /ui resource names, the rows
and details, the MCP tool names, the log lines it writes at startup and the activity events
it publishes on GET /_t33/emit?which=<key>.

GET /_t33/requests returns the raw path + query of every request the App received under
/api/ (how test_proxy_segments sees exactly what the platform sent).
"""
import argparse
import json
import logging
import threading
from pathlib import Path

import redis
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from mcp import types as mcp_types
from mcp.server import Server
from mcp.server.sse import SseServerTransport
from starlette.applications import Starlette
from starlette.routing import Mount, Route

DATA = json.loads((Path(__file__).parent / "t33_data.json").read_text())
logger = logging.getLogger("t33_app")
received = []
redis_url = None

app = FastAPI(docs_url=None, redoc_url=None)


@app.middleware("http")
async def record(request: Request, call_next):
    raw = request.scope.get("raw_path", b"").decode("latin-1")
    if raw.startswith("/api/"):
        received.append({"raw_path": raw, "query": request.scope.get("query_string", b"").decode("latin-1")})
    return await call_next(request)


@app.get("/health")
async def health():
    return {"health": "good", "message": "t33 app ok"}


@app.get("/ui")
async def ui():
    return list(DATA["resources"])


@app.get("/_t33/requests")
async def requests_seen():
    return received


@app.delete("/_t33/requests")
async def requests_clear():
    received.clear()
    return {"ok": True}


@app.get("/_t33/emit")
async def emit(which: str):
    ev = DATA["events"][which]
    r = redis.from_url(redis_url)
    r.xadd("latarnia:streams:" + DATA["stream"], {
        "source": ev["sender"], "data": json.dumps({"content": ev["message"]})})
    return {"ok": True}


@app.get("/api/{resource}")
async def resource_list(resource: str):
    if resource not in DATA["rows"]:
        raise HTTPException(404, "no such resource")
    return DATA["rows"][resource]


@app.get("/api/{resource}/{item_id}")
async def resource_detail(resource: str, item_id: str):
    detail = DATA["details"].get(resource, {}).get(item_id)
    if detail is None:
        raise HTTPException(404, "no such item")
    return detail


mcp_server = Server("t33-app")


@mcp_server.list_tools()
async def list_tools():
    return [mcp_types.Tool(name=n, description="t33 tool",
                           inputSchema={"type": "object", "properties": {}}) for n in DATA["tools"]]


@mcp_server.call_tool()
async def call_tool(name, arguments):
    return [{"type": "text", "text": "ok"}]


def run_mcp(port):
    sse = SseServerTransport("/messages/")

    async def handle_sse(scope, receive, send):
        async with sse.connect_sse(scope, receive, send) as streams:
            await mcp_server.run(streams[0], streams[1], mcp_server.create_initialization_options())
    route = Route("/sse", endpoint=lambda _: None)
    route.app = handle_sse
    uvicorn.run(Starlette(routes=[route, Mount("/messages/", app=sse.handle_post_message)]),
                host="127.0.0.1", port=port, log_level="warning")


def main():
    global redis_url
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, required=True)
    p.add_argument("--mcp-port", type=int)
    p.add_argument("--redis-url")
    p.add_argument("--data-dir")
    p.add_argument("--db-url")
    a = p.parse_args()
    redis_url = a.redis_url
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    for line in DATA["log_lines"]:
        logger.info(line)
    if a.mcp_port:
        threading.Thread(target=run_mcp, args=(a.mcp_port,), daemon=True).start()
    uvicorn.run(app, host="127.0.0.1", port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
