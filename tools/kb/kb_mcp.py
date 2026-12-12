#!/usr/bin/env python3
"""kb_mcp.py - tool server exposing the kb catalog as read-only tools, over MCP and OpenAPI.

Tools: describe_kb, sql, search_text, read_lines (same behaviour as kb_ask.py).
  MCP:      streamable HTTP at /mcp (stateless)
  OpenAPI:  spec at /openapi.json, calls as POST /tools/<name> with a JSON body, answer {"result": "..."}
Every request except GET /openapi.json needs `Authorization: Bearer $KB_MCP_TOKEN`, and the Host
header must be in KB_MCP_ALLOWED_HOSTS.

Environment:
  KB_PSQL               psql command, e.g. "psql -h kb-db -U kb_mcp -d kb" (password via PGPASSWORD)
  KB_MCP_TOKEN          shared secret clients send as a bearer token (required)
  KB_MCP_ALLOWED_HOSTS  comma-separated Host values (default "kb-mcp:8000,localhost:8000")
  KB_MCP_PORT           listen port (default 8000)
Requires the MCP Python SDK 2.x (mcp.server.mcpserver).
"""
import hmac
import json
import os
import sys

import uvicorn
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

from kbtools import CUT_NOTE, KB, LINK_HINT, MAX_RESULT, TOOLS

TOKEN = os.environ.get("KB_MCP_TOKEN", "")
if len(TOKEN) < 24:
    sys.exit("KB_MCP_TOKEN must be set (at least 24 characters)")
kb = KB(os.environ.get("KB_PSQL", "psql -h kb-db -U kb_mcp -d kb"))
HOSTS = [h.strip() for h in os.environ.get("KB_MCP_ALLOWED_HOSTS", "kb-mcp:8000,localhost:8000").split(",") if h.strip()]
INSTRUCTIONS = ("Read-only access to the owner's personal knowledge base: photo and video catalog "
                "(dates, places, people) and chat history (WhatsApp, one text section per chat and year). "
                "Call describe_kb first to learn the schema and conventions. Cite file paths and dates; "
                "do not state facts that are not in tool results.")
RO = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)

server = MCPServer(
    name="kb",
    title="Personal knowledge base",
    instructions=INSTRUCTIONS,
)


@server.tool(annotations=RO)
def describe_kb() -> str:
    """Schema, conventions and current contents of the knowledge base. Call this before other tools."""
    return kb.describe()


@server.tool(annotations=RO, description=(
    "Run one read-only SELECT (or WITH ... SELECT) on the catalog tables item, derived, source. "
    "At most 50 rows are returned and long values are cut. Never select derived.content; use "
    "search_text and read_lines for text." + LINK_HINT))
def sql(query: str) -> str:
    return _safe(kb.sql, query)


@server.tool(annotations=RO)
def search_text(query: str, source: str | None = None, date_from: str | None = None,
                date_to: str | None = None, limit: int = 8) -> str:
    """Full-text search over chat and document text. Supports "exact phrase", OR and -exclude.
    source: optional, e.g. 'whatsapp'. date_from/date_to: optional YYYY-MM-DD, matched against the
    section year. Returns derived ids, item titles, sections, Markdown paths and snippets."""
    return _safe(kb.search_text, query, source, date_from, date_to, limit)


@server.tool(annotations=RO)
def read_lines(derived_id: int, pattern: str | None = None, start: int = 1, count: int = 40) -> str:
    """Read lines of one derived section (e.g. one chat-year). With pattern (case-insensitive regex),
    return only matching lines with one line of context; otherwise count lines from start."""
    return _safe(kb.read_lines, derived_id, pattern, start, count)


def _safe(fn, *args, **kwargs):
    try:
        out = fn(*args, **kwargs)
    except Exception as e:  # return errors to the model instead of failing the call
        return f"error: {e}"
    return out if len(out) <= MAX_RESULT else out[:MAX_RESULT] + CUT_NOTE


# ---------- OpenAPI: the same tools as plain HTTP endpoints ----------
FUNCS = {"describe_kb": kb.describe, "sql": kb.sql, "search_text": kb.search_text, "read_lines": kb.read_lines}
OPS = [("describe_kb", "Schema, conventions and current contents of the knowledge base. Call this before other tools.",
        {"type": "object", "properties": {}})] + \
      [(t["function"]["name"], t["function"]["description"], t["function"]["parameters"]) for t in TOOLS]
SPEC = {
    "openapi": "3.1.0",
    "info": {"title": "kb", "version": "1.0", "description": INSTRUCTIONS},
    "components": {"securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}}},
    "security": [{"bearer": []}],
    "paths": {f"/tools/{n}": {"post": {
        "operationId": n, "summary": d.split(". ")[0], "description": d,
        "requestBody": {"required": False, "content": {"application/json": {"schema": p}}},
        "responses": {"200": {"description": "Tool result as text", "content": {"application/json": {
            "schema": {"type": "object", "properties": {"result": {"type": "string"}}}}}}}}} for n, d, p in OPS},
}
ALLOWED_ARGS = {n: set(p.get("properties", {})) for n, _, p in OPS}


async def openapi_json(request):
    return JSONResponse(SPEC)


async def call_tool(request):
    name = request.path_params["name"]
    if name not in FUNCS:
        return JSONResponse({"error": f"unknown tool {name}"}, status_code=404)
    body = await request.body()
    try:
        args = json.loads(body) if body.strip() else {}
    except ValueError:
        return JSONResponse({"error": "body must be JSON"}, status_code=400)
    if not isinstance(args, dict):
        return JSONResponse({"error": "body must be a JSON object"}, status_code=400)
    args = {k: v for k, v in args.items() if k in ALLOWED_ARGS[name] and v is not None}
    return JSONResponse({"result": await run_in_threadpool(_safe, FUNCS[name], **args)})


class BearerAuth:
    """Check the Host header on every request; require the bearer token except for the public spec."""

    def __init__(self, app):
        self.app = app

    async def _deny(self, send, status, text):
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"text/plain"), (b"www-authenticate", b"Bearer")]})
        await send({"type": "http.response.body", "body": text})

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = dict(scope.get("headers") or [])
            if headers.get(b"host", b"").decode() not in HOSTS:
                return await self._deny(send, 421, b"misdirected request")
            public = scope["method"] == "GET" and scope["path"] == "/openapi.json"
            auth = headers.get(b"authorization", b"").decode()
            if not public and not hmac.compare_digest(auth, f"Bearer {TOKEN}"):
                return await self._deny(send, 401, b"unauthorized")
        await self.app(scope, receive, send)


def main():
    app = server.streamable_http_app(
        stateless_http=True, json_response=True, host="0.0.0.0",
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=HOSTS))
    app.add_route("/openapi.json", openapi_json, methods=["GET"])
    app.add_route("/tools/{name}", call_tool, methods=["POST"])
    uvicorn.run(BearerAuth(app), host="0.0.0.0", port=int(os.environ.get("KB_MCP_PORT", "8000")),
                log_level="warning", lifespan="on")


if __name__ == "__main__":
    main()
