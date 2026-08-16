import os
import socket
import threading
import time

import pytest
import uvicorn
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

from examples.aggregate_proxy import build_http_app


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def proxy_url():
    """Serve the aggregate proxy over real HTTP in a background thread."""
    saved = os.environ.get("PROXY_TOKEN")
    os.environ["PROXY_TOKEN"] = "test-secret"
    port = _free_port()
    config = uvicorn.Config(
        build_http_app(), host="127.0.0.1", port=port, log_level="error"
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started, "uvicorn did not start"
    yield f"http://127.0.0.1:{port}/mcp"
    server.should_exit = True
    thread.join(timeout=5)
    assert not thread.is_alive(), "uvicorn thread leaked"
    if saved is None:
        os.environ.pop("PROXY_TOKEN", None)
    else:
        os.environ["PROXY_TOKEN"] = saved


def _client(url: str, token: str | None) -> Client:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return Client(StreamableHttpTransport(url, headers=headers))


async def test_one_endpoint_exposes_all_backend_tools(proxy_url):
    async with _client(proxy_url, "test-secret") as client:
        tools = {t.name for t in await client.list_tools()}
    assert {"search_notes", "add_note"} <= tools


async def test_tool_call_hits_shared_backend_state(proxy_url):
    async with _client(proxy_url, "test-secret") as client:
        added = await client.call_tool("add_note", {"text": "pineapple on the list"})
        assert added.data["text"] == "pineapple on the list"
        found = await client.call_tool("search_notes", {"query": "pineapple"})
        # State lives in the backend, shared across calls — the whole point.
        assert any(n["text"] == "pineapple on the list" for n in found.data)


async def test_input_schema_comes_from_the_real_signature(proxy_url):
    async with _client(proxy_url, "test-secret") as client:
        tools = {t.name: t for t in await client.list_tools()}
    schema = tools["search_notes"].inputSchema
    assert schema["properties"].keys() == {"query"}
    assert "query" in schema.get("required", [])


async def test_wrong_token_cannot_even_list_tools(proxy_url):
    with pytest.raises(Exception):
        async with _client(proxy_url, "wrong") as client:
            await client.list_tools()


async def test_wrong_token_cannot_call(proxy_url):
    with pytest.raises(Exception):
        async with _client(proxy_url, "wrong") as client:
            await client.call_tool("search_notes", {"query": "x"})


async def test_missing_token_is_rejected(proxy_url):
    with pytest.raises(Exception):
        async with _client(proxy_url, None) as client:
            await client.call_tool("search_notes", {"query": "x"})


async def test_layer2_check_holds_even_without_the_middleware():
    # Bypass BearerGuard entirely (in-memory transport): the per-tool check
    # must still reject, because there is no HTTP auth header to find.
    os.environ["PROXY_TOKEN"] = "test-secret"
    from examples.aggregate_proxy import build_server

    async with Client(build_server()) as client:
        with pytest.raises(Exception):
            await client.call_tool("search_notes", {"query": "x"})
