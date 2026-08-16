"""Aggregate MCP proxy: one MCP endpoint in front of your whole tool layer.

Minimal teaching implementation of tutorial §3. The point of the pattern:

- Your tools KEEP LIVING in your backend as plain functions with whatever
  state they already share (db handles, caches, auth context). Nothing about
  them becomes "an MCP server" — MCP is only the protocol exit.
- `claude -p` connects to ONE server and sees N tools, instead of connecting
  to N servers per spawned turn (§3.2: per-turn connection storms, partial
  availability, and per-server env plumbing).

Auth is layered the way §3.4 prescribes ("只在 list 一处裁是防君子"):

1. An ASGI middleware rejects EVERY request without the bearer token —
   including `tools/list`, so an unauthenticated client can't even
   enumerate your tool surface.
2. Each tool call re-checks inside the handler (defense in depth; in a
   multi-user gateway this second layer is also where per-identity
   filtering goes).

Run:
    export PROXY_TOKEN=dev-secret
    python examples/aggregate_proxy.py           # serves 127.0.0.1:8930/mcp

Then point a turn at it (tutorial §3.3):
    claude -p --input-format stream-json --output-format stream-json \
      --mcp-config '{"mcpServers":{"backend":{"type":"http",
        "url":"http://127.0.0.1:8930/mcp",
        "headers":{"Authorization":"Bearer dev-secret"}}}}' \
      --allowedTools "mcp__backend__*" --verbose

The demo backend is an in-memory note store — deliberately boring, so the
shape of the pattern stays visible.
"""

from __future__ import annotations

import inspect
import os
import secrets
import threading
from typing import Any, Callable

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_headers

# --- your backend's tool layer (stand-in) ---------------------------------
# In a real gateway these functions already exist and share real state; the
# proxy below is the only new code the migration adds.

_NOTES: dict[int, str] = {1: "buy oat milk", 2: "rotate the api token"}
_NEXT_ID = 3
_NOTES_LOCK = threading.Lock()  # sync tools may run on worker threads


def search_notes(query: str) -> list[dict[str, Any]]:
    """Search notes by substring. Returns [{id, text}] for matches."""
    q = query.lower()
    with _NOTES_LOCK:
        return [{"id": i, "text": t} for i, t in _NOTES.items() if q in t.lower()]


def add_note(text: str) -> dict[str, Any]:
    """Add a note and return {id, text}."""
    global _NEXT_ID
    with _NOTES_LOCK:
        note_id = _NEXT_ID
        _NEXT_ID += 1
        _NOTES[note_id] = text
    return {"id": note_id, "text": text}


BACKEND_TOOLS: list[Callable[..., Any]] = [search_notes, add_note]

# --- the aggregate proxy ---------------------------------------------------


def _token_ok(authorization: str) -> bool:
    """Constant-time bearer check. No PROXY_TOKEN configured = reject all.

    Compared as bytes: compare_digest on str raises TypeError for non-ASCII
    input, which would turn a garbage header into a 500 instead of a 401.
    """
    expected = os.environ.get("PROXY_TOKEN")
    if not expected:
        return False
    return secrets.compare_digest(
        authorization.encode("utf-8"), f"Bearer {expected}".encode("utf-8")
    )


def _check_token() -> None:
    """Per-call re-check (layer 2). Fail closed.

    NB: fastmcp's get_http_headers() STRIPS `authorization` by default
    (it's on the library's forwarding-unsafe list); ask for it explicitly.
    """
    got = get_http_headers(include={"authorization"}).get("authorization", "")
    if not _token_ok(got):
        raise PermissionError("bad or missing bearer token")


class BearerGuard:
    """ASGI middleware: reject any HTTP request without the token (layer 1).

    Covers tools/list too — anything reachable from a spawned CLI is
    reachable from localhost at large, so the example ships with auth ON.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":  # pass lifespan etc. through
            await self.app(scope, receive, send)
            return
        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope.get("headers", [])
        }
        if not _token_ok(headers.get("authorization", "")):
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [(b"content-type", b"text/plain")],
                }
            )
            await send({"type": "http.response.body", "body": b"unauthorized"})
            return
        await self.app(scope, receive, send)


def build_server(tools: list[Callable[..., Any]] | None = None) -> FastMCP:
    server: FastMCP = FastMCP("backend")

    for fn in tools if tools is not None else BACKEND_TOOLS:
        # Registration is generic on purpose: adding a tool to the backend
        # registry is the whole story; no per-tool MCP code.
        def make_wrapper(inner: Callable[..., Any]) -> Callable[..., Any]:
            def wrapper(**kwargs: Any) -> Any:
                _check_token()
                return inner(**kwargs)

            wrapper.__name__ = inner.__name__
            wrapper.__doc__ = inner.__doc__
            # Preserve signature AND parameter annotations so FastMCP derives
            # the input schema from the real tool, not from **kwargs. The
            # return annotation is intentionally dropped: strict return
            # schemas trip generation for plain JSON-able values.
            wrapper.__signature__ = inspect.signature(inner)  # type: ignore[attr-defined]
            wrapper.__annotations__ = {
                k: v for k, v in inner.__annotations__.items() if k != "return"
            }
            return wrapper

        server.tool(make_wrapper(fn))

    return server


def build_http_app(tools: list[Callable[..., Any]] | None = None) -> Any:
    """The deployable ASGI app: FastMCP http app wrapped in the token guard."""
    return BearerGuard(build_server(tools).http_app(path="/mcp"))


if __name__ == "__main__":
    import uvicorn

    if not os.environ.get("PROXY_TOKEN"):
        raise SystemExit("PROXY_TOKEN is not set; refusing to serve unauthenticated")
    uvicorn.run(build_http_app(), host="127.0.0.1", port=8930)
