"""The transports at the wire.

``tests/test_transport.py`` pins what the selector decides;
``mcp.run`` is monkeypatched in every one of those tests, so nothing
there opens a socket. These tests do: the configured app is bound to
a port the OS picks (never a fixed one — the maintainer's machine has
Apache on 8000), the SDK's own client for that transport connects,
and ``get_book_summary`` answers from a temp book. The negative half
is the Host allow list at the wire: a forged header is refused with
421, the names a loopback bind must keep (``localhost`` was the
regression) are not, and a configured list is the one enforced.
stdio is the control: the server as a subprocess, the way every
existing launcher runs it.
"""

import contextlib
import os
import sys
import threading
import time

import anyio
import httpx
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.sse import sse_client
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client

from gnucash_mcp import server as server_module
from gnucash_mcp.server import _configure_transport

LOOPBACK = "127.0.0.1"


@pytest.fixture(scope="module", autouse=True)
def _load_all_tool_modules():
    """Same as test_tools: the tool wrappers live in register() closures
    and only enter the FastMCP registry when a module is enabled."""
    pre_tools = dict(server_module.mcp._tool_manager._tools)
    server_module._reset_lazy_load_state()
    server_module._apply_module_filter("all")
    yield
    added = set(server_module.mcp._tool_manager._tools) - set(pre_tools)
    for name in added:
        del server_module.mcp._tool_manager._tools[name]
    server_module._reset_lazy_load_state()


@pytest.fixture
def served_book(test_book, monkeypatch):
    """Point the server module at a temp book and put every setting the
    transport step touches back afterwards; the FastMCP instance is
    process-wide and other test modules read its defaults."""
    monkeypatch.setenv("GNUCASH_BOOK_PATH", str(test_book))
    server_module._book = None
    settings = server_module.mcp.settings
    saved = (settings.host, settings.port, settings.transport_security)
    yield test_book
    settings.host, settings.port, settings.transport_security = saved
    # A StreamableHTTPSessionManager runs once per instance; leave the
    # server able to build a fresh one.
    server_module.mcp._session_manager = None
    server_module._book = None


@contextlib.contextmanager
def _serve(app):
    """Run a Starlette app under uvicorn on a free loopback port, in a
    thread, for the life of the block."""
    config = uvicorn.Config(
        app, host=LOOPBACK, port=0, log_level="warning", lifespan="on"
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not server.started:
        if time.monotonic() > deadline or not thread.is_alive():
            raise RuntimeError("uvicorn did not start")
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield port
    finally:
        server.should_exit = True
        thread.join(timeout=30)


def _env(**kw):
    return {f"GNUCASH_MCP_{k}": v for k, v in kw.items()}


async def _round_trip(connect):
    """initialize, list tools, call get_book_summary; return its text."""
    async with connect as streams:
        read, write = streams[0], streams[1]
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            assert "get_book_summary" in {t.name for t in tools.tools}
            result = await session.call_tool("get_book_summary", {})
            assert not result.isError, result.content
            return result.content[0].text


def _summary_over(connect):
    return anyio.run(_round_trip, connect)


def _assert_is_the_book(text):
    assert "Book:" in text
    assert "Currency: USD" in text
    assert "Assets:Checking" in text or "Chart of accounts:" in text


class TestStreamableHttp:
    @pytest.fixture
    def port(self, served_book):
        assert _configure_transport(_env(TRANSPORT="streamable-http"), 1) == (
            "streamable-http"
        )
        with _serve(server_module.mcp.streamable_http_app()) as port:
            yield port

    def test_tool_call_round_trip(self, port):
        text = _summary_over(streamable_http_client(f"http://{LOOPBACK}:{port}/mcp"))
        _assert_is_the_book(text)

    def test_localhost_is_served_too(self, port):
        """The regression: replacing the SDK's loopback list with the bind
        address refused every client that said ``localhost``."""
        text = _summary_over(streamable_http_client(f"http://localhost:{port}/mcp"))
        _assert_is_the_book(text)

    def test_forged_host_header_is_refused(self, port):
        r = httpx.get(f"http://{LOOPBACK}:{port}/mcp", headers={"Host": "evil.example"})
        assert r.status_code == 421
        assert "Invalid Host header" in r.text

    @pytest.mark.parametrize("name", ["127.0.0.1", "localhost", "[::1]"])
    def test_loopback_names_pass_the_gate(self, port, name):
        r = httpx.get(
            f"http://{LOOPBACK}:{port}/mcp", headers={"Host": f"{name}:{port}"}
        )
        assert r.status_code != 421, r.text


class TestSse:
    @pytest.fixture
    def port(self, served_book):
        assert _configure_transport(_env(TRANSPORT="sse"), 1) == "sse"
        with _serve(server_module.mcp.sse_app()) as port:
            yield port

    def test_tool_call_round_trip(self, port):
        text = _summary_over(sse_client(f"http://{LOOPBACK}:{port}/sse"))
        _assert_is_the_book(text)

    def test_localhost_is_served_too(self, port):
        text = _summary_over(sse_client(f"http://localhost:{port}/sse"))
        _assert_is_the_book(text)

    def test_forged_host_header_is_refused(self, port):
        r = httpx.get(f"http://{LOOPBACK}:{port}/sse", headers={"Host": "evil.example"})
        assert r.status_code == 421


class TestConfiguredAllowList:
    """GNUCASH_MCP_ALLOWED_HOSTS replaces the list wholesale, and the list
    installed is the one the wire enforces: the configured name passes,
    the loopback names no longer do. This is the LAN-bind shape (the
    resolver derives the same kind of list from a non-loopback bind)
    exercised without needing a second interface."""

    @pytest.fixture
    def port(self, served_book):
        env = _env(TRANSPORT="streamable-http", ALLOWED_HOSTS="books.example")
        _configure_transport(env, 1)
        with _serve(server_module.mcp.streamable_http_app()) as port:
            yield port

    def test_configured_name_passes(self, port):
        r = httpx.get(f"http://{LOOPBACK}:{port}/mcp", headers={"Host": "books.example"})
        assert r.status_code != 421, r.text

    def test_loopback_is_refused_once_a_list_is_configured(self, port):
        r = httpx.get(f"http://{LOOPBACK}:{port}/mcp", headers={"Host": f"localhost:{port}"})
        assert r.status_code == 421


class TestStdio:
    def test_subprocess_round_trip(self, test_book):
        """The default transport, as a client launches it: a fresh
        process on ``python -m gnucash_mcp`` with the book in its env."""
        env = {
            **os.environ,
            "GNUCASH_BOOK_PATH": str(test_book),
            "GNUCASH_MCP_TRANSPORT": "stdio",
        }
        params = StdioServerParameters(
            command=sys.executable, args=["-m", "gnucash_mcp"], env=env
        )

        async def run():
            with anyio.fail_after(120):
                return await _round_trip(stdio_client(params))

        _assert_is_the_book(anyio.run(run))
